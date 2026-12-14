#include "core/storage.h"

#include "util/serialize.h"

#include <algorithm>
#include <array>
#include <cerrno>
#include <climits>
#include <cstdio>
#include <cstring>
#include <format>
#include <limits>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <utility>

#ifdef _WIN32
#define NOMINMAX
#include <windows.h>
#include <io.h>
#else
#include <fcntl.h>
#include <sys/file.h>
#include <sys/types.h>
#include <unistd.h>
#endif

namespace bound {

std::optional<Bytes> MemoryStore::get(ByteSpan key) const {
    const auto found = data_.find(Bytes(key.begin(), key.end()));
    if (found == data_.end()) return std::nullopt;
    return found->second;
}

void MemoryStore::write(const WriteBatch& batch) {
    for (const WriteBatch::Op& op : batch.ops()) {
        if (op.value) {
            data_[op.key] = *op.value;
        } else {
            data_.erase(op.key);
        }
    }
}

std::optional<Bytes> prefix_successor(ByteSpan prefix) {
    Bytes next(prefix.begin(), prefix.end());
    while (!next.empty() && next.back() == 0xff) next.pop_back();
    if (next.empty()) return std::nullopt;
    ++next.back();
    return next;
}

void MemoryStore::scan(ByteSpan prefix, bool reverse, const std::function<bool(ByteSpan key, ByteSpan value)>& f) const {
    const Bytes start(prefix.begin(), prefix.end());
    const auto matches = [&](const Bytes& key) {
        return key.size() >= start.size() && std::equal(start.begin(), start.end(), key.begin());
    };
    if (!reverse) {
        for (auto it = data_.lower_bound(start); it != data_.end() && matches(it->first); ++it) {
            if (!f(it->first, it->second)) return;
        }
        return;
    }
    const std::optional<Bytes> after = prefix_successor(prefix);
    auto it = after ? data_.lower_bound(*after) : data_.end();
    while (it != data_.begin()) {
        --it;
        if (!matches(it->first) || !f(it->first, it->second)) return;
    }
}

BlockPos MemoryBlockStore::append(const Block& block) {
    const std::lock_guard lock(mutex_);
    Bytes data = block.serialize();
    if (data.size() > BlockStore::kMaxRecordSize) throw std::runtime_error("block too large to store");
    const std::uint32_t offset = static_cast<std::uint32_t>(blocks_.size());
    blocks_.push_back(std::move(data));
    return {0, offset};
}

Block MemoryBlockStore::read(BlockPos pos) const {
    const std::lock_guard lock(mutex_);
    if (pos.file != 0 || pos.offset >= blocks_.size()) throw std::runtime_error("no block is stored there");
    return Block::deserialize(blocks_[pos.offset]);
}

namespace {

constexpr std::array<std::uint8_t, 4> kMagic{'B', 'O', 'N', 'D'};
constexpr std::uint32_t kRecordHeader = 8;  // magic + length

struct FileCloser {
    void operator()(std::FILE* f) const { std::fclose(f); }
};
using File = std::unique_ptr<std::FILE, FileCloser>;

File open_file(const std::filesystem::path& path, const char* mode) {
#ifdef _WIN32
    const std::wstring wide_mode(mode, mode + std::char_traits<char>::length(mode));
    std::FILE* f = nullptr;
    if (_wfopen_s(&f, path.c_str(), wide_mode.c_str()) != 0) return nullptr;
    return File(f);
#else
    return File(std::fopen(path.c_str(), mode));
#endif
}

// Pushes the bytes past both the C library's buffer and the OS cache, onto the disk.
void sync(std::FILE* f, const std::filesystem::path& path) {
#ifdef _WIN32
    const bool ok = std::fflush(f) == 0 && _commit(_fileno(f)) == 0;
#else
    const bool ok = std::fflush(f) == 0 && fsync(fileno(f)) == 0;
#endif
    if (!ok) throw std::runtime_error("can't write " + path.string());
}

// Flushes a directory's entries: a new file's contents can be synced while its name still lives
// only in a cache that a power cut discards, so creating a file (or the block directory itself)
// is only durable once the directory holding it is synced too. Syncing a directory a filesystem
// won't support fails loudly here rather than quietly leaving that window open.
void sync_dir(const std::filesystem::path& path) {
#ifdef _WIN32
    const HANDLE dir = ::CreateFileW(path.c_str(), GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                                    nullptr, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
    if (dir == INVALID_HANDLE_VALUE) {
        throw std::runtime_error("can't sync directory " + path.string() + ": error " + std::to_string(::GetLastError()));
    }
    const bool ok = ::FlushFileBuffers(dir) != 0;
    const DWORD error = ::GetLastError();
    ::CloseHandle(dir);
    if (!ok) throw std::runtime_error("can't sync directory " + path.string() + ": error " + std::to_string(error));
#else
    const int fd = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) throw std::runtime_error("can't sync directory " + path.string() + ": " + std::strerror(errno));
    if (::fsync(fd) != 0) {
        const std::string what = std::strerror(errno);
        ::close(fd);
        throw std::runtime_error("can't sync directory " + path.string() + ": " + what);
    }
    ::close(fd);
#endif
}

// Seeks to a 64-bit offset. Windows' long is 32 bits, so there the 64-bit variant is used; on
// POSIX long is 64 bits wherever BlockPos offsets (32 bits) need seeking, and an offset that
// doesn't fit simply fails instead of wrapping.
bool seek_to(std::FILE* f, std::uint64_t offset) {
#ifdef _WIN32
    return _fseeki64(f, static_cast<__int64>(offset), SEEK_SET) == 0;
#else
    return std::in_range<long>(offset) && std::fseek(f, static_cast<long>(offset), SEEK_SET) == 0;
#endif
}

std::uint64_t current_size(const std::filesystem::path& path) {
    return std::filesystem::exists(path) ? static_cast<std::uint64_t>(std::filesystem::file_size(path)) : 0;
}

}  // namespace

// The directory lock a FlatFileBlockStore holds for its whole life: an flock on a ".lock" file
// inside the directory (POSIX), a LockFileEx byte range on the same file (Windows). Taking it
// without waiting means a second writer fails to open at once instead of handing out duplicate
// BlockPos values; closing the handle releases it, on destruction and on exceptions alike.
struct FlatFileBlockStore::Lock {
    Lock(const Lock&) = delete;
    Lock& operator=(const Lock&) = delete;

#ifdef _WIN32
    HANDLE handle = INVALID_HANDLE_VALUE;

    explicit Lock(const std::filesystem::path& dir) {
        const std::filesystem::path path = dir / L".lock";
        handle = ::CreateFileW(path.c_str(), GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                               nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
        if (handle == INVALID_HANDLE_VALUE) {
            const DWORD error = ::GetLastError();
            if (error == ERROR_SHARING_VIOLATION) throw std::runtime_error("block directory already in use: " + dir.string());
            throw std::runtime_error("can't lock " + path.string() + ": error " + std::to_string(error));
        }
        OVERLAPPED overlapped{};
        if (!::LockFileEx(handle, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY, 0, MAXDWORD, MAXDWORD, &overlapped)) {
            const DWORD error = ::GetLastError();
            ::CloseHandle(handle);
            handle = INVALID_HANDLE_VALUE;
            if (error == ERROR_LOCK_VIOLATION) throw std::runtime_error("block directory already in use: " + dir.string());
            throw std::runtime_error("can't lock block directory " + dir.string() + ": error " + std::to_string(error));
        }
    }

    ~Lock() {
        if (handle != INVALID_HANDLE_VALUE) {
            OVERLAPPED overlapped{};
            ::UnlockFileEx(handle, 0, MAXDWORD, MAXDWORD, &overlapped);
            ::CloseHandle(handle);
        }
    }
#else
    int fd = -1;

    explicit Lock(const std::filesystem::path& dir) {
        const std::filesystem::path path = dir / ".lock";
        fd = ::open(path.c_str(), O_CREAT | O_RDWR | O_CLOEXEC, 0644);
        if (fd < 0) throw std::runtime_error("can't open lock file " + path.string() + ": " + std::strerror(errno));
        while (::flock(fd, LOCK_EX | LOCK_NB) != 0) {
            if (errno == EINTR) continue;
            const int error = errno;
            const std::string what = std::strerror(error);
            ::close(fd);
            fd = -1;
            if (error == EWOULDBLOCK) throw std::runtime_error("block directory already in use: " + dir.string());
            throw std::runtime_error("can't lock block directory " + dir.string() + ": " + what);
        }
    }

    ~Lock() {
        if (fd >= 0) ::close(fd);  // closing releases the flock
    }
#endif
};

FlatFileBlockStore::~FlatFileBlockStore() = default;

FlatFileBlockStore::FlatFileBlockStore(std::filesystem::path dir, std::uint32_t max_file_size)
    : dir_(std::move(dir)), max_file_size_(max_file_size) {
    const bool existed = std::filesystem::exists(dir_);
    std::filesystem::create_directories(dir_);
    if (!existed) sync_dir(dir_.parent_path().empty() ? std::filesystem::path(".") : dir_.parent_path());
    lock_ = std::make_unique<Lock>(dir_);
    sync_dir(dir_);  // the lock file's and any pre-existing block files' entries, however they got there
    while (std::filesystem::exists(file_path(file_ + 1))) ++file_;
    size_ = current_size(file_path(file_));
}

std::filesystem::path FlatFileBlockStore::file_path(std::uint32_t file) const {
    return dir_ / std::format("blk{:05}.dat", file);
}

BlockPos FlatFileBlockStore::append(const Block& block) {
    const std::lock_guard lock(mutex_);
    const Bytes data = block.serialize();
    if (data.size() > BlockStore::kMaxRecordSize) throw std::runtime_error("block too large to store");
    const std::uint64_t record = kRecordHeader + static_cast<std::uint64_t>(data.size());
    if (size_ > 0 && (size_ > max_file_size_ || record > max_file_size_ - size_)) {
        ++file_;
        size_ = current_size(file_path(file_));
    }
    if (size_ > std::numeric_limits<std::uint32_t>::max()) {
        // A BlockPos offset is 32 bits: rather than hand back a wrapped position that points
        // somewhere else entirely, refuse (a pre-existing file this large can only have come
        // from outside this store, since rotation keeps ours under max_file_size).
        throw std::runtime_error(std::format("{} is too large for a block offset", file_path(file_).string()));
    }

    ByteWriter w;
    w.bytes(kMagic);
    w.u32(static_cast<std::uint32_t>(data.size()));
    w.bytes(data);
    const std::filesystem::path path = file_path(file_);
    const bool created = !std::filesystem::exists(path);
    const File f = open_file(path, "ab");
    if (!f || std::fwrite(w.data().data(), 1, w.data().size(), f.get()) != w.data().size()) {
        throw std::runtime_error("can't write " + path.string());
    }
    sync(f.get(), path);
    if (created) sync_dir(dir_);  // the new file's name must reach the disk before any index entry points at it

    const BlockPos pos{file_, static_cast<std::uint32_t>(size_)};
    size_ += record;
    return pos;
}

Block FlatFileBlockStore::read(BlockPos pos) const {
    const std::lock_guard lock(mutex_);
    const std::filesystem::path path = file_path(pos.file);
    const File f = open_file(path, "rb");
    if (!f) throw std::runtime_error("can't open " + path.string());
    std::array<std::uint8_t, kRecordHeader> header{};
    if (!seek_to(f.get(), pos.offset) ||
        std::fread(header.data(), 1, header.size(), f.get()) != header.size()) {
        throw std::runtime_error(std::format("{} ends before offset {}", path.string(), pos.offset));
    }
    ByteReader r(header);
    if (!std::ranges::equal(r.bytes(kMagic.size()), kMagic)) {
        throw std::runtime_error(std::format("no block record at {} offset {}", path.string(), pos.offset));
    }
    const std::uint32_t length = r.u32();
    if (length > BlockStore::kMaxRecordSize) throw std::runtime_error("block record with an impossible length in " + path.string());
    Bytes data(length);
    if (std::fread(data.data(), 1, data.size(), f.get()) != data.size()) {
        throw std::runtime_error("block record cut short in " + path.string());
    }
    return Block::deserialize(data);
}

}  // namespace bound
