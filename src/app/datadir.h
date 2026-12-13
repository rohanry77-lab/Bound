#pragma once

// What the programs agree on: which network (--mainnet, --testnet, --regtest), where its data
// directory is, and the RPC cookie in it.

#include "core/params.h"

#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace bound {

inline std::optional<std::string> env(const char* name) {
#ifdef _WIN32
    char* value = nullptr;
    std::size_t length = 0;
    if (_dupenv_s(&value, &length, name) != 0 || value == nullptr) return std::nullopt;
    std::string result(value);
    std::free(value);
    return result;
#else
    const char* value = std::getenv(name);
    return value ? std::optional<std::string>(value) : std::nullopt;
#endif
}

// %APPDATA%\BOUND\<network> on Windows, ~/.bound/<network> elsewhere (testnet, mainnet, regtest).
inline std::filesystem::path default_datadir(Network network = kDefaultNetwork) {
    const std::string name(network_name(network));
#ifdef _WIN32
    if (const auto appdata = env("APPDATA")) return std::filesystem::path(*appdata) / "BOUND" / name;
#else
    if (const auto home = env("HOME")) return std::filesystem::path(*home) / ".bound" / name;
#endif
    return std::filesystem::path("bound-data") / name;
}

inline std::filesystem::path cookie_path(const std::filesystem::path& datadir) { return datadir / ".cookie"; }

// The data directory holds the wallet and the RPC cookie, so a newly created one is
// owner-only (0700) regardless of the process umask, and secret files in it are tightened
// to owner read/write (0600).  A pre-existing data directory keeps the permissions its
// operator set: tightening it could break a deliberate multi-user setup (e.g. an explorer
// running as another local user), so create_private_datadir only restricts a directory it
// actually created.  On Windows both are no-ops (profile ACLs are the boundary there).
inline void restrict_to_owner(const std::filesystem::path& path) {
#ifndef _WIN32
    std::error_code ignored;
    std::filesystem::permissions(
        path, std::filesystem::perms::owner_read | std::filesystem::perms::owner_write,
        std::filesystem::perm_options::replace, ignored);
#else
    (void)path;
#endif
}

inline void create_private_datadir(const std::filesystem::path& datadir) {
    std::error_code ec;
    const bool existed = std::filesystem::exists(datadir, ec);
    std::filesystem::create_directories(datadir, ec);
    if (ec) throw std::runtime_error("can't create data directory " + datadir.string() + ": " + ec.message());
    if (!existed) {
#ifndef _WIN32
        std::error_code ignored;
        std::filesystem::permissions(datadir, std::filesystem::perms::owner_all,
                                     std::filesystem::perm_options::replace, ignored);
#endif
    }
}

// Milestone 10: takes --mainnet, --testnet and --regtest out of `args` (among the first `scan` of
// them; all by default) and returns that network, or kDefaultNetwork if none is there. Throws
// std::invalid_argument if two different ones are given.
inline Network take_network(std::vector<std::string_view>& args, std::size_t scan = SIZE_MAX) {
    std::optional<Network> chosen;
    for (std::size_t i = 0; i < args.size() && i < scan;) {
        const std::optional<Network> n = network_flag(args[i]);
        if (!n) {
            ++i;
            continue;
        }
        if (chosen && *chosen != *n) throw std::invalid_argument("choose one network: --mainnet, --testnet or --regtest");
        chosen = n;
        args.erase(args.begin() + static_cast<std::ptrdiff_t>(i));
        if (scan != SIZE_MAX) --scan;
    }
    return chosen.value_or(kDefaultNetwork);
}

}  // namespace bound
