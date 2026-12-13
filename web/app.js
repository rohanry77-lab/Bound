let sessionToken = "";
let walletData = null;
let miningData = null;
let transactionData = [];
const COINBASE_MATURITY = 100;
const EXISTING_PAYOUT_ADDRESS = "95AoWs4UCxxhthzKXudXTjBL4qCyMbmZdHiBH6KFwz7MbyGnEba";

const $ = id => document.getElementById(id);

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.add("show");
  setTimeout(() => el.classList.remove("show"), 2800);
}

async function api(method, params = []) {
  const response = await fetch("/api/rpc", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-BOUND-Token": sessionToken
    },
    body: JSON.stringify({method, params})
  });

  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Request failed");
  return data.result;
}

function scrollToTop() {
  if (typeof window.scrollTo === "function") {
    window.scrollTo(0, 0);
    return;
  }
  if (document.documentElement) document.documentElement.scrollTop = 0;
  if (document.body) document.body.scrollTop = 0;
}

function navigate(page) {
  document.querySelectorAll(".page").forEach(el =>
    el.classList.toggle("active", el.id === page)
  );

  const navTarget = page === "managementPage" ? "miningPage" : page;
  document.querySelectorAll(".nav-item").forEach(el =>
    el.classList.toggle("selected", el.dataset.page === navTarget)
  );

  // Pages have very different heights (Mining can list 100 payouts). Keeping
  // the old offset can place the newly selected page past its own content, so
  // always start a page at the top.
  scrollToTop();

  if (page === "miningPage") {
    refreshMining();
    refreshProfileOptions();
  }
  if (page === "activity") refreshTransactions();
  if (page === "networkPage") refreshNetwork();
  if (page === "managementPage") openManagement();
}

// Delegate navigation clicks. This also covers buttons added or re-rendered
// after startup (for example the Mining page entry to Mining Management).
document.addEventListener("click", event => {
  const button = event.target.closest("[data-page]");
  if (!button) return;
  event.preventDefault();
  navigate(button.dataset.page);
});

function amount(value) {
  return Number(value || 0).toFixed(8);
}

function renderTransactions(target, transactions) {
  target.replaceChildren();

  if (!transactions.length) {
    target.innerHTML = '<div class="empty">No transactions found.</div>';
    return;
  }

  transactions.forEach(tx => {
    const value = Number(tx.amount || 0);
    const received = value >= 0;
    const row = document.createElement("div");
    row.className = "tx";

    const icon = document.createElement("div");
    icon.className = "tx-icon";
    icon.textContent = received ? "↙" : "↗";

    const main = document.createElement("div");
    main.className = "tx-main";

    const title = document.createElement("b");
    title.textContent = (tx.category || "Transaction").toUpperCase();

    const detail = document.createElement("small");
    detail.textContent =
      `Block ${tx.blockheight ?? "Pending"} · ${tx.confirmations ?? 0} confirmations`;

    main.append(title, detail);

    const amountText = document.createElement("span");
    amountText.className = "tx-amount " + (received ? "positive" : "negative");
    amountText.textContent = (received ? "+" : "") + amount(value);

    row.append(icon, main, amountText);
    target.append(row);
  });
}

async function refreshTransactions() {
  try {
    transactionData = await api("listtransactions", [100]);
    renderTransactions($("allTransactions"), transactionData.slice().reverse());
    renderTransactions($("recent"), transactionData.slice(-5).reverse());
  } catch (error) {
    $("allTransactions").textContent = error.message;
  }
}

function renderMiningHistory(target, transactions) {
  target.replaceChildren();

  const rewards = (Array.isArray(transactions) ? transactions : [])
    .filter(tx =>
      (tx.category === "generate" || tx.category === "immature") &&
      Number(tx.amount || 0) > 0
    )
    .sort((a, b) =>
      Number(b.blockheight || b.time || 0) -
      Number(a.blockheight || a.time || 0)
    );

  if (!rewards.length) {
    target.innerHTML = '<div class="empty">No mining payouts found in the latest 100 wallet records.</div>';
    return {total: 0, confirmed: 0, pending: 0};
  }

  let total = 0;
  let confirmed = 0;
  let pending = 0;

  rewards.forEach(tx => {
    const value = Number(tx.amount || 0);
    const confirmations = Number(tx.confirmations || 0);
    const mature = tx.category !== "immature" &&
                   confirmations >= COINBASE_MATURITY;

    total += value;
    if (mature) confirmed += value;
    else pending += value;

    const row = document.createElement("div");
    row.className = "mining-payout";

    const details = document.createElement("div");
    details.className = "mining-payout-details";

    const heading = document.createElement("b");
    heading.textContent = "Mining reward";

    const meta = document.createElement("small");
    meta.textContent =
      `Block ${tx.blockheight ?? "Unknown"} · ${confirmations} confirmations`;

    const txid = document.createElement("small");
    txid.className = "mining-txid";
    txid.textContent = "TXID: " + (tx.txid || "Unavailable");

    const timestamp = Number(tx.time ?? tx.timereceived ?? 0);
    const date = document.createElement("small");
    date.textContent = timestamp > 0
      ? new Date(timestamp * 1000).toLocaleString()
      : "Date unavailable";

    details.append(heading, meta, txid, date);

    const right = document.createElement("div");
    right.className = "mining-payout-right";

    const amountText = document.createElement("b");
    amountText.className = "positive";
    amountText.textContent = "+" + amount(value);

    const status = document.createElement("span");
    status.className = "reward-status " + (mature ? "confirmed" : "pending");
    status.textContent = mature ? "Confirmed" : "Immature";

    right.append(amountText, status);
    row.append(details, right);
    target.append(row);
  });

  return {total, confirmed, pending};
}

async function refreshMining() {
  const history = $("miningHistory");
  history.innerHTML = '<div class="empty">Loading mining payouts...</div>';

  try {
    const [mining, height, wallet, transactions] = await Promise.all([
      api("getmininginfo"),
      api("getblockcount"),
      api("getwalletinfo"),
      api("listtransactions", [100])
    ]);

    miningData = mining;

    $("miningStatus").textContent =
      mining.mining ? "Mining" : (mining.status || "Stopped");

    $("miningDescription").textContent = mining.mining
      ? "Your node is configured to mine."
      : "Background mining is currently stopped.";

    $("mineHash").textContent =
      Number(mining.hashespersec || 0).toLocaleString() + " H/s";

    $("blocksFound").textContent =
      Number(mining.blocksfound || 0).toLocaleString();

    $("mineThreads").textContent = mining.threads ?? "—";
    $("difficulty").textContent =
      Number(mining.difficulty || 0).toPrecision(5);

    $("mineHeight").textContent = Number(height).toLocaleString();

    const totals = renderMiningHistory(history, transactions);

    $("totalMiningRewards").textContent = amount(totals.total);
    $("confirmedMiningRewards").textContent = amount(totals.confirmed);
    $("pendingMiningRewards").textContent = amount(totals.pending);

    if (!$("mineAddress").value.trim()) {
      $("mineAddress").value = EXISTING_PAYOUT_ADDRESS;
    }

    $("threads").value = mining.threads || 1;
  } catch (error) {
    $("miningStatus").textContent = "Unavailable";
    $("miningDescription").textContent = error.message;
    history.textContent = "Unable to load mining payouts: " + error.message;
  }
}
async function refreshNetwork() {
  try {
    const [height, mining] = await Promise.all([
      api("getblockcount"),
      api("getmininginfo")
    ]);

    $("networkHeight").textContent = Number(height).toLocaleString();
    $("networkMining").textContent = mining.status || "Unknown";
    $("networkDifficulty").textContent =
      Number(mining.difficulty || 0).toPrecision(5);
    $("pooledtx").textContent = mining.pooledtx ?? "—";
  } catch (error) {
    toast(error.message);
  }
}

async function refresh() {
  try {
    const [wallet, height, mining] = await Promise.all([
      api("getwalletinfo"),
      api("getblockcount"),
      api("getmininginfo")
    ]);

    walletData = wallet;
    miningData = mining;

    $("connection").textContent = "Connected";
    $("connectionDot").style.background = "#42d69a";

    $("balance").textContent = amount(wallet.balance);
    $("unconfirmed").textContent = amount(wallet.unconfirmed_balance);
    $("immature").textContent = amount(wallet.immature_balance);
    $("height").textContent = Number(height).toLocaleString();

    $("mining").textContent = mining.status || "Unknown";
    $("hashrate").textContent =
      Number(mining.hashespersec || 0).toLocaleString() + " H/s";

    $("walletStatus").textContent = wallet.locked ? "Locked" : "Unlocked";
    $("txcount").textContent = wallet.txcount;
    $("sendBalance").textContent = amount(wallet.balance) + " BOUND";

    $("securityStatus").textContent =
      wallet.locked ? "Wallet locked" : "Wallet unlocked";

    await refreshTransactions();

  } catch (error) {
    $("connection").textContent = "Connection error";
    $("connectionDot").style.background = "#ff7373";
    console.error(error);
  }
}

$("newAddress").addEventListener("click", async () => {
  try {
    const address = await api("getnewaddress");
    $("address").textContent = address;
    toast("New receiving address generated.");
  } catch (error) {
    toast(error.message);
  }
});

$("copyAddress").addEventListener("click", async () => {
  const address = $("address").textContent;
  if (!address || address.includes("No address")) {
    toast("Generate an address first.");
    return;
  }

  try {
    await navigator.clipboard.writeText(address);
    toast("Address copied.");
  } catch {
    toast("Clipboard unavailable. Copy the address manually.");
  }
});

$("sendButton").addEventListener("click", async () => {
  const address = $("recipient").value.trim();
  const value = $("amount").value;
  const quantity = Number(value);

  if (!address || !Number.isFinite(quantity) || quantity <= 0) {
    toast("Enter a valid recipient and amount.");
    return;
  }

  if (quantity > Number(walletData?.balance || 0)) {
    toast("Insufficient available balance.");
    return;
  }

  if (!confirm(
    `Confirm BOUND transfer?\n\nRecipient: ${address}\nAmount: ${quantity} BOUND\n\nNetwork: Regtest`
  )) return;

  const button = $("sendButton");
  button.disabled = true;
  button.textContent = "Submitting...";

  try {
    const txid = await api("sendtoaddress", [address, quantity]);

    alert("Transaction submitted successfully.\n\nTransaction ID:\n" + txid);

    $("recipient").value = "";
    $("amount").value = "";

    await refresh();
    navigate("home");
  } catch (error) {
    toast("Transfer failed: " + error.message);
  } finally {
    button.disabled = false;
    button.textContent = "Review transaction →";
  }
});

$("startMining").addEventListener("click", async () => {
  const threads = Number($("threads").value);
  const customAddress = $("mineAddress").value.trim();

  if (!Number.isInteger(threads) || threads < 1 || threads > 1024) {
    toast("Enter a valid thread count.");
    return;
  }

  if (!confirm(
    `Start BOUND mining using ${threads} CPU threads?`
  )) return;

  try {
    const payout = customAddress || EXISTING_PAYOUT_ADDRESS;
    await api("setmining", [true, payout, threads]);

    toast("Mining started.");
    await refresh();
    await refreshMining();
  } catch (error) {
    toast("Mining error: " + error.message);
  }
});

$("stopMining").addEventListener("click", async () => {
  if (!confirm("Stop background mining?")) return;

  try {
    await api("setmining", [false]);
    toast("Mining stopped.");
    await refresh();
    await refreshMining();
  } catch (error) {
    toast(error.message);
  }
});

$("unlockWallet").addEventListener("click", async () => {
  const passphrase = $("passphrase").value;
  const timeout = Number($("timeout").value);

  if (!passphrase) {
    toast("Enter your wallet passphrase.");
    return;
  }

  try {
    await api("walletpassphrase", [passphrase, timeout]);
    $("passphrase").value = "";
    toast("Wallet unlocked.");
    await refresh();
  } catch (error) {
    toast("Unlock failed: " + error.message);
  }
});

$("lockWallet").addEventListener("click", async () => {
  if (!confirm("Lock your BOUND wallet now?")) return;

  try {
    await api("walletlock");
    toast("Wallet locked.");
    await refresh();
  } catch (error) {
    toast(error.message);
  }
});

$("refreshActivity").addEventListener("click", refreshTransactions);
$("refreshMining").addEventListener("click", refreshMining);
$("refreshNetwork").addEventListener("click", refreshNetwork);

async function initialize() {
  try {
    const response = await fetch("/api/session");
    if (!response.ok) throw new Error("Session initialization failed");

    const data = await response.json();
    sessionToken = data.token;

    await refresh();
    await initManagement();
    setInterval(refresh, 15000);
    setInterval(refreshNotifications, 30000);
  } catch (error) {
    $("connection").textContent = "Not connected";
    console.error(error);
  }
}

initialize();

/* ============================================================
   Mining management (multi-address profiles, rewards, reports)
   Additive module. Existing wallet/mining functions above are untouched.
   ============================================================ */

const mgmt = {
  loaded: false,
  tab: "dashboard",
  addresses: [],
  profiles: [],
  preferences: {},
  capabilities: {},
  limitations: [],
  selectedProfile: null,
  state: {},
  payoutOffset: 0,
  payoutLimit: 20,
  payoutResult: null,
  sessionOffset: 0,
  eventOffset: 0,
  report: null
};

function mgmtNode(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function mgmtEmpty(node, message) {
  node.replaceChildren(mgmtNode("div", "empty", message));
}

function mgmtAmount(value) {
  return Number(value || 0).toFixed(8);
}

function mgmtInt(value) {
  return Number(value || 0).toLocaleString();
}

function mgmtWhen(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString();
}

function mgmtShort(address) {
  const text = String(address || "");
  return text.length > 18 ? text.slice(0, 9) + "…" + text.slice(-6) : text;
}

function mgmtBadge(text, cls) {
  return mgmtNode("span", "mgmt-badge " + (cls || ""), text);
}

function mgmtLine(parent, label, value, cls) {
  const row = mgmtNode("div", "mgmt-line " + (cls || ""));
  row.append(mgmtNode("span", "", label), mgmtNode("b", "", value));
  parent.append(row);
  return row;
}

function mgmtDuration(seconds) {
  const total = Number(seconds || 0);
  if (!total) return "—";
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (hours) return hours + "h " + minutes + "m";
  if (minutes) return minutes + "m " + (total % 60) + "s";
  return total + "s";
}

async function mgmtApi(path) {
  const response = await fetch(path, {
    headers: { "X-BOUND-Token": sessionToken }
  });
  let data = null;
  try { data = await response.json(); } catch {}
  if (!response.ok) {
    throw new Error((data && data.error) || "Management request failed");
  }
  return data;
}

async function mgmtAction(action, payload = {}) {
  const response = await fetch("/api/management/action", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-BOUND-Token": sessionToken
    },
    body: JSON.stringify({ action, payload })
  });
  let data = null;
  try { data = await response.json(); } catch {}
  if (!response.ok) {
    throw new Error((data && data.error) || "Management action failed");
  }
  return data.result;
}

async function mgmtDownload(path, filename) {
  const response = await fetch(path, {
    headers: { "X-BOUND-Token": sessionToken }
  });
  if (!response.ok) {
    let message = "Export failed";
    try { message = (await response.json()).error || message; } catch {}
    throw new Error(message);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function mgmtBanner(message, kind) {
  const banner = $("mgmtBanner");
  if (!message) {
    banner.hidden = true;
    banner.textContent = "";
    banner.className = "mgmt-banner";
    return;
  }
  banner.hidden = false;
  banner.className = "mgmt-banner " + (kind || "warning");
  banner.textContent = message;
}

function renderMgmtBanner() {
  if (mgmt.state && mgmt.state.node_state === "offline") {
    mgmtBanner(
      "The BOUND node RPC is unreachable right now. Saved management data is still available; live figures resume when the node answers.",
      "error"
    );
    return;
  }
  if (mgmt.capabilities && mgmt.capabilities.address_index === false) {
    mgmtBanner(
      "Address index is disabled on this node. Wallet rewards are tracked from recent wallet history; watch-only addresses have no history and no per-address hash rate exists.",
      "warning"
    );
    return;
  }
  mgmtBanner("");
}

function fillProfileSelect(select, emptyLabel) {
  if (!select) return;
  const current = select.value;
  select.replaceChildren();
  if (emptyLabel) {
    select.append(new Option(emptyLabel, ""));
  }
  mgmt.profiles.forEach(profile => {
    const suffix = profile.is_archived ? " (archived)" : "";
    const active = profile.is_active_payout ? " · active payout" : "";
    select.append(
      new Option(
        profile.name + " · " + mgmtShort(profile.address) + " · " + profile.threads + "t" + active + suffix,
        String(profile.id)
      )
    );
  });
  const known = mgmt.profiles.some(profile => String(profile.id) === current);
  const preferred = mgmt.selectedProfile ? String(mgmt.selectedProfile.id) : "";
  select.value = known ? current : (preferred || (mgmt.profiles[0] ? String(mgmt.profiles[0].id) : ""));
}

function fillAddressSelect(select, emptyLabel) {
  if (!select) return;
  const current = select.value;
  select.replaceChildren();
  if (emptyLabel) select.append(new Option(emptyLabel, ""));
  mgmt.addresses.forEach(address => {
    const label = address.label + " · " + mgmtShort(address.address) + (address.is_archived ? " (archived)" : "");
    select.append(new Option(label, String(address.id)));
  });
  if (mgmt.addresses.some(address => String(address.id) === current)) {
    select.value = current;
  }
}

function refreshProfileOptions() {
  fillProfileSelect($("mineProfileSelect"), "");
  fillProfileSelect($("mgmtProfileSelect"), "Select a profile…");
  fillAddressSelect($("mgmtPayoutAddress"), "All addresses");
  fillAddressSelect($("mgmtReportAddress"), "All addresses");
  const selected = mgmt.selectedProfile;
  if (selected && $("mgmtThreads") && !$("mgmtThreads").dataset.touched) {
    $("mgmtThreads").value = selected.threads || 1;
  }
  if ($("mineAddress") && selected && !$("mineAddress").dataset.touched) {
    $("mineAddress").value = selected.address || $("mineAddress").value;
  }
}

async function loadBootstrap() {
  const data = await mgmtApi("/api/management/bootstrap");
  mgmt.addresses = data.addresses || [];
  mgmt.profiles = data.profiles || [];
  mgmt.preferences = data.preferences || {};
  mgmt.capabilities = data.capabilities || {};
  mgmt.limitations = data.limitations || [];
  mgmt.selectedProfile = data.selected_profile || null;
  mgmt.state = data.state || {};
  mgmt.loaded = true;
  refreshProfileOptions();
  renderMgmtBanner();
  return data;
}

async function initManagement() {
  try {
    await loadBootstrap();
    await refreshNotifications();
  } catch (error) {
    console.warn("Mining management unavailable:", error.message);
  }
}

async function refreshNotifications() {
  try {
    const data = await mgmtApi("/api/management/events?limit=1&acknowledged=0");
    const badge = $("notifyCount");
    if (!badge) return;
    const unread = Number(data.unread || 0);
    badge.textContent = unread > 99 ? "99+" : String(unread);
    badge.hidden = unread <= 0;
  } catch {
    /* notifications are optional; keep the wallet UI working */
  }
}

function updateNotifyBadge(unread) {
  const badge = $("notifyCount");
  if (!badge) return;
  const count = Number(unread || 0);
  badge.textContent = count > 99 ? "99+" : String(count);
  badge.hidden = count <= 0;
}

function setMgmtTab(tab) {
  mgmt.tab = tab || "dashboard";
  document.querySelectorAll(".mgmt-tab").forEach(button =>
    button.classList.toggle("active", button.dataset.mgmtTab === mgmt.tab)
  );
  document.querySelectorAll(".mgmt-tab-panel").forEach(panel =>
    panel.classList.toggle("active", panel.id === "mgmtPanel" + mgmt.tab.charAt(0).toUpperCase() + mgmt.tab.slice(1))
  );
  // Panels differ in height; avoid staying scrolled below the switched panel.
  scrollToTop();
  loadMgmtTab(mgmt.tab);
}

function loadMgmtTab(tab) {
  if (tab === "dashboard") return refreshDashboard();
  if (tab === "addresses") return refreshAddresses();
  if (tab === "sessions") return refreshSessions(true);
  if (tab === "payouts") return refreshPayouts(true);
  if (tab === "reports") return runReport();
  if (tab === "events") return refreshEvents(true);
  if (tab === "backups") return refreshBackups();
  if (tab === "network") return refreshNetworkMgmt();
  return Promise.resolve();
}

async function openManagement() {
  try {
    await loadBootstrap();
  } catch (error) {
    mgmtBanner("Management backend unavailable: " + error.message, "error");
  }
  renderMgmtBanner();
  setMgmtTab(mgmt.tab || "dashboard");
}

async function refreshDashboard() {
  try {
    const data = await mgmtApi("/api/management/dashboard");
    const live = data.live || {};
    const info = live.mining || {};
    $("mgmtNode").textContent = live.online ? (info.mining ? "Mining" : "Online") : "Offline";
    $("mgmtSyncAt").textContent = data.state.last_success_at
      ? "Synced " + mgmtWhen(data.state.last_success_at)
      : "Not synced yet";
    $("mgmtHeight").textContent = mgmtInt(live.height);
    $("mgmtHash").textContent = Number(info.hashespersec || 0).toLocaleString() + " H/s";
    $("mgmtThreadsNow").textContent = info.threads ?? "—";
    $("mgmtDifficulty").textContent = Number(info.difficulty || 0).toPrecision(5);
    $("mgmtActive").textContent = data.state.active_address || info.address || "None";
    $("mgmtActive").title = data.state.active_address || info.address || "";
    const managed = (data.rewards && data.rewards.managed) || {};
    $("mgmtRewardsTotal").textContent = mgmtAmount(managed.total);
    $("mgmtRewardsDetail").textContent =
      mgmtInt(managed.count) + " rewards · " + mgmtAmount(managed.confirmed) + " confirmed";
    $("mgmtRewardsPending").textContent = mgmtAmount(managed.pending);

    const selected = data.selected_profile;
    if (selected) {
      mgmt.selectedProfile = selected;
      if ($("mgmtProfileSelect")) $("mgmtProfileSelect").value = String(selected.id);
      if ($("mgmtThreads") && !$("mgmtThreads").dataset.touched) {
        $("mgmtThreads").value = selected.threads || 1;
      }
    }
    mgmt.state = data.state || mgmt.state;
    mgmt.capabilities = data.capabilities || mgmt.capabilities;
    mgmt.limitations = data.limitations || mgmt.limitations;
    renderMgmtBanner();
    renderPayoutList($("mgmtRecentPayouts"), data.recent_payouts || [], true);
    renderEventList($("mgmtRecentEvents"), data.recent_events || [], true);
    renderLimitations($("mgmtLimitations"), data.limitations || []);
    await refreshMgmtStats();
  } catch (error) {
    mgmtBanner("Dashboard unavailable: " + error.message, "error");
  }
}

function renderLimitations(target, items) {
  if (!target) return;
  target.replaceChildren();
  if (!items.length) {
    target.append(mgmtNode("p", "muted", "No limitations reported."));
    return;
  }
  const list = mgmtNode("ul", "limitation-list");
  items.forEach(text => list.append(mgmtNode("li", "", text)));
  target.append(list);
}

async function refreshMgmtStats() {
  const target = $("mgmtStatsChart");
  if (!target) return;
  const hours = Number($("mgmtStatsRange") ? $("mgmtStatsRange").value : 24);
  try {
    const data = await mgmtApi("/api/management/statistics?hours=" + hours);
    target.replaceChildren();
    const points = data.points || [];
    const buckets = data.reward_buckets || [];
    if (!points.length && !buckets.length) {
      mgmtEmpty(target, "No statistics recorded in this period yet.");
      return;
    }
    if (points.length) {
      target.append(mgmtNode("div", "chart-caption", "Node hash rate (H/s)"));
      target.append(lineChart(points.map(point => Number(point.hashrate || 0)), "#f7931a"));
    }
    if (buckets.length) {
      target.append(mgmtNode("div", "chart-caption", "Rewards observed per day (BOUND)"));
      target.append(barChart(buckets.map(bucket => Number(bucket.amount || 0)), "#42d69a"));
    }
    if (data.points && data.points.length === 1) {
      target.append(mgmtNode("p", "note", "Only one sample so far. The chart grows as background sync runs."));
    }
  } catch (error) {
    mgmtEmpty(target, error.message);
  }
}

function svgBase(width, height) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 " + width + " " + height);
  svg.setAttribute("role", "img");
  svg.setAttribute("class", "mgmt-svg");
  return svg;
}

function lineChart(values, color) {
  const width = 320;
  const height = 86;
  const svg = svgBase(width, height);
  const safe = values.length ? values : [0];
  const max = Math.max(...safe, 1);
  const step = safe.length > 1 ? width / (safe.length - 1) : width;
  const points = safe.map((value, index) => {
    const x = index * step;
    const y = height - 6 - (value / max) * (height - 14);
    return x.toFixed(1) + "," + y.toFixed(1);
  });
  const grid = document.createElementNS("http://www.w3.org/2000/svg", "line");
  grid.setAttribute("x1", "0"); grid.setAttribute("x2", String(width));
  grid.setAttribute("y1", String(height - 6)); grid.setAttribute("y2", String(height - 6));
  grid.setAttribute("stroke", "#2b3c4f"); grid.setAttribute("stroke-width", "1");
  svg.append(grid);
  if (safe.length > 1) {
    const polyline = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    polyline.setAttribute("points", points.join(" "));
    polyline.setAttribute("fill", "none");
    polyline.setAttribute("stroke", color);
    polyline.setAttribute("stroke-width", "2.2");
    polyline.setAttribute("stroke-linejoin", "round");
    polyline.setAttribute("stroke-linecap", "round");
    svg.append(polyline);
  }
  const dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  const last = points[points.length - 1].split(",");
  dot.setAttribute("cx", last[0]); dot.setAttribute("cy", last[1]); dot.setAttribute("r", "3.2");
  dot.setAttribute("fill", color);
  svg.append(dot);
  const caption = document.createElementNS("http://www.w3.org/2000/svg", "text");
  caption.setAttribute("x", "2"); caption.setAttribute("y", "12");
  caption.setAttribute("fill", "#91a0b3"); caption.setAttribute("font-size", "9");
  caption.textContent = "max " + Number(max).toLocaleString();
  svg.append(caption);
  return svg;
}

function barChart(values, color) {
  const width = 320;
  const height = 72;
  const svg = svgBase(width, height);
  const safe = values.length ? values : [0];
  const max = Math.max(...safe, 0.00000001);
  const gap = 2;
  const barWidth = Math.max(1, (width - gap * (safe.length - 1)) / safe.length);
  safe.forEach((value, index) => {
    const barHeight = Math.max(value > 0 ? 2 : 0, (value / max) * (height - 16));
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", String(index * (barWidth + gap)));
    rect.setAttribute("y", String(height - 6 - barHeight));
    rect.setAttribute("width", String(barWidth));
    rect.setAttribute("height", String(barHeight));
    rect.setAttribute("rx", "1.5");
    rect.setAttribute("fill", color);
    svg.append(rect);
  });
  const baseLine = document.createElementNS("http://www.w3.org/2000/svg", "line");
  baseLine.setAttribute("x1", "0"); baseLine.setAttribute("x2", String(width));
  baseLine.setAttribute("y1", String(height - 6)); baseLine.setAttribute("y2", String(height - 6));
  baseLine.setAttribute("stroke", "#2b3c4f"); baseLine.setAttribute("stroke-width", "1");
  svg.append(baseLine);
  const caption = document.createElementNS("http://www.w3.org/2000/svg", "text");
  caption.setAttribute("x", "2"); caption.setAttribute("y", "12");
  caption.setAttribute("fill", "#91a0b3"); caption.setAttribute("font-size", "9");
  caption.textContent = "max " + Number(max).toFixed(8);
  svg.append(caption);
  return svg;
}

/* ---------------------------- addresses ---------------------------- */

function renderAddressList(target, items) {
  if (!target) return;
  target.replaceChildren();
  if (!items.length) {
    target.append(mgmtNode("div", "empty", "No managed addresses yet. Import an existing address above."));
    return;
  }
  items.forEach(item => {
    const card = mgmtNode("div", "mgmt-card" + (item.is_archived ? " archived" : ""));
    card.dataset.addressId = item.id;
    const head = mgmtNode("div", "mgmt-card-head");
    const title = mgmtNode("div", "mgmt-card-title");
    title.append(mgmtNode("b", "", item.label));
    const badges = mgmtNode("div", "mgmt-badges");
    if (item.is_active) badges.append(mgmtBadge("Active payout", "active"));
    if (item.is_archived) badges.append(mgmtBadge("Archived", "muted"));
    badges.append(mgmtBadge(item.is_wallet_owned ? "Wallet address" : "Watch-only", item.is_wallet_owned ? "wallet" : "muted"));
    title.append(badges);
    head.append(title);
    const copy = mgmtNode("button", "text-button", "Copy");
    copy.dataset.copy = item.address;
    head.append(copy);
    card.append(head);

    const addressLine = mgmtNode("code", "mgmt-address-code", item.address);
    card.append(addressLine);

    const summary = mgmtNode("div", "mgmt-card-grid");
    mgmtLine(summary, "Total", mgmtAmount(item.rewards_total));
    mgmtLine(summary, "Confirmed", mgmtAmount(item.rewards_confirmed));
    mgmtLine(summary, "Pending", mgmtAmount(item.rewards_pending));
    mgmtLine(summary, "Payouts", mgmtInt(item.payout_count));
    mgmtLine(summary, "Last block", item.last_block ?? "—");
    mgmtLine(summary, "Last reward", mgmtWhen(item.last_reward_at));
    card.append(summary);
    card.append(mgmtNode("p", "mgmt-source", "Source: " + (item.source || "unknown")));

    const actions = mgmtNode("div", "mgmt-actions");
    const rename = mgmtNode("button", "mini-button", "Rename");
    rename.dataset.act = "rename"; rename.dataset.id = item.id;
    actions.append(rename);
    const sync = mgmtNode("button", "mini-button", "Sync");
    sync.dataset.act = "sync"; sync.dataset.id = item.id;
    actions.append(sync);
    const profileButton = mgmtNode("button", "mini-button", "New profile");
    profileButton.dataset.act = "create-profile"; profileButton.dataset.id = item.id;
    actions.append(profileButton);
    const archive = mgmtNode("button", "mini-button danger", item.is_archived ? "Restore" : "Archive");
    archive.dataset.act = item.is_archived ? "restore" : "archive"; archive.dataset.id = item.id;
    actions.append(archive);
    card.append(actions);

    const profiles = mgmt.profiles.filter(profile => Number(profile.address_id) === Number(item.id));
    if (profiles.length) {
      const wrapper = mgmtNode("div", "mgmt-profiles");
      wrapper.append(mgmtNode("small", "mgmt-sub-label", "Profiles"));
      profiles.forEach(profile => {
        const row = mgmtNode("div", "mgmt-profile-row");
        const text = mgmtNode("div", "mgmt-profile-text");
        text.append(mgmtNode("b", "", profile.name));
        text.append(mgmtNode("small", "", profile.threads + " threads" + (profile.is_selected ? " · selected" : "") + (profile.is_archived ? " · archived" : "")));
        row.append(text);
        const select = mgmtNode("button", "mini-button", "Use");
        select.dataset.act = "select-profile"; select.dataset.profileId = profile.id;
        row.append(select);
        const useMine = mgmtNode("button", "mini-button", "Mine");
        useMine.dataset.act = "mine-profile"; useMine.dataset.profileId = profile.id;
        row.append(useMine);
        wrapper.append(row);
      });
      card.append(wrapper);
    }
    target.append(card);
  });
}

async function refreshAddresses() {
  try {
    await loadBootstrap();
    const params = new URLSearchParams();
    const search = $("mgmtAddressSearch") ? $("mgmtAddressSearch").value.trim() : "";
    if (search) params.set("search", search);
    if ($("mgmtIncludeArchived") && $("mgmtIncludeArchived").checked) params.set("include_archived", "1");
    const data = await mgmtApi("/api/management/addresses?" + params.toString());
    renderAddressList($("mgmtAddressList"), data.items || []);
  } catch (error) {
    mgmtEmpty($("mgmtAddressList"), error.message);
  }
}

async function importAddressFromForm() {
  const address = $("mgmtAddressInput").value.trim();
  if (!address) { toast("Enter an existing BOUND address."); return; }
  const payload = {
    address,
    label: $("mgmtAddressLabel").value.trim(),
    profile_name: $("mgmtAddressProfile").value.trim(),
    threads: Number($("mgmtAddressThreads").value || 1),
    create_profile: true,
    allow_external: $("mgmtAllowExternal").checked
  };
  try {
    const detail = await mgmtAction("address.import", payload);
    toast("Imported " + detail.label + ".");
    $("mgmtAddressInput").value = "";
    $("mgmtAddressLabel").value = "";
    $("mgmtAddressProfile").value = "";
    await loadBootstrap();
    await refreshAddresses();
  } catch (error) {
    toast(error.message);
  }
}

function renderDiscovery(items) {
  const target = $("mgmtDiscoverList");
  target.replaceChildren();
  if (!items.length) {
    mgmtEmpty(target, "No wallet addresses found in current outputs or recent transactions.");
    return;
  }
  items.forEach(item => {
    const row = mgmtNode("div", "mgmt-card compact");
    const head = mgmtNode("div", "mgmt-card-head");
    const title = mgmtNode("div", "mgmt-card-title");
    title.append(mgmtNode("b", "", item.short || mgmtShort(item.address)));
    title.append(mgmtNode("small", "", "Coins: " + mgmtInt(item.coins) + " · Amount: " + mgmtAmount(item.amount)));
    head.append(title);
    if (item.imported) {
      head.append(mgmtBadge("Imported", "active"));
    } else {
      const button = mgmtNode("button", "mini-button", "Import");
      button.dataset.act = "import-discovered";
      button.dataset.address = item.address;
      head.append(button);
    }
    row.append(head);
    row.append(mgmtNode("code", "mgmt-address-code", item.address));
    target.append(row);
  });
}

async function discoverAddresses() {
  const panel = $("mgmtDiscoverPanel");
  const target = $("mgmtDiscoverList");
  panel.hidden = false;
  mgmtEmpty(target, "Scanning wallet (read-only)…");
  try {
    const data = await mgmtApi("/api/management/discover?limit=200");
    renderDiscovery(data.items || []);
  } catch (error) {
    mgmtEmpty(target, error.message);
  }
}

/* ---------------------------- sessions ---------------------------- */

function renderSessionList(target, data) {
  target.replaceChildren();
  if (!data.items.length) {
    mgmtEmpty(target, "No mining sessions recorded yet.");
    return;
  }
  data.items.forEach(session => {
    const card = mgmtNode("div", "mgmt-card compact");
    const head = mgmtNode("div", "mgmt-card-head");
    const title = mgmtNode("div", "mgmt-card-title");
    title.append(mgmtNode("b", "", session.address_label || mgmtShort(session.address)));
    title.append(mgmtNode("small", "", session.profile_name || "No profile"));
    head.append(title);
    head.append(mgmtBadge(session.status, session.status === "running" ? "active" : session.status === "switched" ? "warn" : "muted"));
    card.append(head);
    const grid = mgmtNode("div", "mgmt-card-grid");
    mgmtLine(grid, "Started", mgmtWhen(session.started_at));
    mgmtLine(grid, "Ended", session.ended_at ? mgmtWhen(session.ended_at) : "—");
    mgmtLine(grid, "Duration", mgmtDuration(session.duration_seconds));
    mgmtLine(grid, "Threads", session.threads);
    mgmtLine(grid, "Blocks", mgmtInt(session.blocks_found));
    mgmtLine(grid, "Rewards", mgmtAmount(session.rewards_observed));
    card.append(grid);
    if (session.stop_reason) card.append(mgmtNode("p", "mgmt-source", session.stop_reason));
    target.append(card);
  });
  const from = data.offset + 1;
  const to = data.offset + data.items.length;
  $("mgmtSessionPage").textContent = from + "–" + to + " of " + data.total;
}

async function refreshSessions(reset) {
  if (reset) mgmt.sessionOffset = 0;
  try {
    const params = new URLSearchParams({
      limit: "20",
      offset: String(mgmt.sessionOffset)
    });
    const status = $("mgmtSessionStatus") ? $("mgmtSessionStatus").value : "";
    if (status) params.set("status", status);
    const data = await mgmtApi("/api/management/sessions?" + params.toString());
    renderSessionList($("mgmtSessionList"), data);
  } catch (error) {
    mgmtEmpty($("mgmtSessionList"), error.message);
  }
}

/* ---------------------------- payouts ---------------------------- */

function payoutStatusClass(status) {
  if (status === "confirmed") return "active";
  if (status === "pending") return "warn";
  return "muted";
}

function renderPayoutList(target, items, compact) {
  if (!target) return;
  target.replaceChildren();
  if (!items.length) {
    mgmtEmpty(target, "No payouts match these filters yet.");
    return;
  }
  items.forEach(item => {
    const card = mgmtNode("div", "mgmt-card compact payout-card");
    const head = mgmtNode("div", "mgmt-card-head");
    const title = mgmtNode("div", "mgmt-card-title");
    title.append(mgmtNode("b", "", item.address_label || item.managed_address || mgmtShort(item.address)));
    title.append(mgmtNode("small", "", (item.category || "reward") + " · Block " + (item.block_height ?? "unknown")));
    head.append(title);
    const right = mgmtNode("div", "mgmt-payout-amount");
    right.append(mgmtNode("b", "positive", "+" + mgmtAmount(item.amount)));
    right.append(mgmtBadge(item.status, payoutStatusClass(item.status)));
    head.append(right);
    card.append(head);

    const grid = mgmtNode("div", "mgmt-card-grid");
    mgmtLine(grid, "Confirmations", mgmtInt(item.confirmations));
    mgmtLine(grid, "Date", mgmtWhen(item.date));
    card.append(grid);

    if (!compact) {
      const txid = mgmtNode("div", "mgmt-txid-row");
      txid.append(mgmtNode("small", "mgmt-txid", "TXID: " + (item.txid || "unavailable")));
      const copy = mgmtNode("button", "mini-button", "Copy TXID");
      copy.dataset.copy = item.txid || "";
      txid.append(copy);
      card.append(txid);
    }
    target.append(card);
  });
}

function payoutFilterParams(limit, offset) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if ($("mgmtPayoutAddress") && $("mgmtPayoutAddress").value) params.set("address_id", $("mgmtPayoutAddress").value);
  if ($("mgmtPayoutSearch") && $("mgmtPayoutSearch").value.trim()) params.set("search", $("mgmtPayoutSearch").value.trim());
  if ($("mgmtPayoutStatus") && $("mgmtPayoutStatus").value) params.set("status", $("mgmtPayoutStatus").value);
  if ($("mgmtPayoutCategory") && $("mgmtPayoutCategory").value) params.set("category", $("mgmtPayoutCategory").value);
  if ($("mgmtPayoutFrom") && $("mgmtPayoutFrom").value) params.set("date_from", $("mgmtPayoutFrom").value);
  if ($("mgmtPayoutTo") && $("mgmtPayoutTo").value) params.set("date_to", $("mgmtPayoutTo").value);
  if ($("mgmtPayoutSort") && $("mgmtPayoutSort").value) params.set("sort", $("mgmtPayoutSort").value);
  return params;
}

async function refreshPayouts(reset) {
  if (reset) mgmt.payoutOffset = 0;
  try {
    const params = payoutFilterParams(mgmt.payoutLimit, mgmt.payoutOffset);
    const data = await mgmtApi("/api/management/payouts?" + params.toString());
    mgmt.payoutResult = data;
    renderPayoutList($("mgmtPayoutList"), data.items || []);
    $("mgmtPayoutTotal").textContent = mgmtAmount(data.totals.total);
    $("mgmtPayoutCount").textContent = mgmtInt(data.total) + " records";
    $("mgmtPayoutConfirmed").textContent = mgmtAmount(data.totals.confirmed);
    $("mgmtPayoutPending").textContent = mgmtAmount(data.totals.pending);
    $("mgmtPayoutOrphan").textContent = mgmtAmount(data.totals.orphaned);
    const from = data.total ? data.offset + 1 : 0;
    const to = data.offset + (data.items || []).length;
    $("mgmtPayoutPage").textContent = from + "–" + to + " of " + data.total;
  } catch (error) {
    mgmtEmpty($("mgmtPayoutList"), error.message);
  }
}

/* ---------------------------- reports ---------------------------- */

function defaultReportDates() {
  const today = new Date();
  const start = new Date(today.getTime() - 29 * 86400000);
  const iso = date => date.toISOString().slice(0, 10);
  if (!$("mgmtReportFrom").value) $("mgmtReportFrom").value = iso(start);
  if (!$("mgmtReportTo").value) $("mgmtReportTo").value = iso(today);
}

async function runReport() {
  defaultReportDates();
  const params = new URLSearchParams({
    date_from: $("mgmtReportFrom").value,
    date_to: $("mgmtReportTo").value
  });
  if ($("mgmtReportAddress").value) params.set("address_id", $("mgmtReportAddress").value);
  try {
    const data = await mgmtApi("/api/management/report?" + params.toString());
    mgmt.report = data;
    $("mgmtReportTotal").textContent = mgmtAmount(data.totals.total);
    $("mgmtReportCount").textContent = mgmtInt(data.totals.count) + " records";
    $("mgmtReportConfirmed").textContent = mgmtAmount(data.totals.confirmed);
    const target = $("mgmtReportRows");
    target.replaceChildren();
    if (!data.rows.length) {
      mgmtEmpty(target, "No rewards in this date range.");
    } else {
      data.rows.forEach(row => {
        const card = mgmtNode("div", "mgmt-card compact");
        const head = mgmtNode("div", "mgmt-card-head");
        const title = mgmtNode("div", "mgmt-card-title");
        title.append(mgmtNode("b", "", row.label || mgmtShort(row.address)));
        title.append(mgmtNode("small", "", mgmtShort(row.address)));
        head.append(title);
        head.append(mgmtNode("b", "positive", "+" + mgmtAmount(row.total)));
        card.append(head);
        const grid = mgmtNode("div", "mgmt-card-grid");
        mgmtLine(grid, "Rewards", mgmtInt(row.count));
        mgmtLine(grid, "Confirmed", mgmtAmount(row.confirmed));
        mgmtLine(grid, "Pending", mgmtAmount(row.pending));
        mgmtLine(grid, "Orphaned", mgmtAmount(row.orphaned));
        mgmtLine(grid, "Last block", row.last_block ?? "—");
        card.append(grid);
        target.append(card);
      });
    }
    const chart = $("mgmtReportChart");
    chart.replaceChildren();
    if (!data.daily.length) {
      mgmtEmpty(chart, "No daily reward data in this range.");
    } else {
      chart.append(mgmtNode("div", "chart-caption", "Daily observed rewards (BOUND)"));
      chart.append(barChart(data.daily.map(day => Number(day.amount || 0)), "#f7931a"));
      const first = data.daily[0].day;
      const last = data.daily[data.daily.length - 1].day;
      const labels = mgmtNode("div", "chart-labels");
      labels.append(mgmtNode("span", "", first), mgmtNode("span", "", last));
      chart.append(labels);
    }
  } catch (error) {
    mgmtEmpty($("mgmtReportRows"), error.message);
    mgmtEmpty($("mgmtReportChart"), error.message);
  }
}

/* ---------------------------- events ---------------------------- */

function severityClass(severity) {
  if (severity === "success") return "active";
  if (severity === "warning") return "warn";
  if (severity === "error") return "danger";
  return "muted";
}

function renderEventList(target, items, compact) {
  if (!target) return;
  target.replaceChildren();
  if (!items.length) {
    mgmtEmpty(target, "No events match these filters.");
    return;
  }
  items.forEach(event => {
    const card = mgmtNode("div", "mgmt-card compact event-card");
    const head = mgmtNode("div", "mgmt-card-head");
    const title = mgmtNode("div", "mgmt-card-title");
    title.append(mgmtNode("b", "", event.message));
    title.append(mgmtNode("small", "", mgmtWhen(event.created_at) + " · " + event.type));
    head.append(title);
    head.append(mgmtBadge(event.severity, severityClass(event.severity)));
    card.append(head);
    if (event.address_label || event.address_text) {
      card.append(mgmtNode("p", "mgmt-source", "Address: " + (event.address_label || mgmtShort(event.address_text))));
    }
    if (!compact && !event.acknowledged) {
      const ack = mgmtNode("button", "mini-button", "Mark read");
      ack.dataset.act = "ack-event"; ack.dataset.id = event.id;
      card.append(ack);
    }
    target.append(card);
  });
}

async function refreshEvents(reset) {
  if (reset) mgmt.eventOffset = 0;
  try {
    const params = new URLSearchParams({
      limit: "20",
      offset: String(mgmt.eventOffset)
    });
    const severity = $("mgmtEventSeverity") ? $("mgmtEventSeverity").value : "";
    const search = $("mgmtEventFilter") ? $("mgmtEventFilter").value.trim() : "";
    if (severity) params.set("severity", severity);
    if (search) params.set("search", search);
    if ($("mgmtEventUnread") && $("mgmtEventUnread").checked) params.set("acknowledged", "0");
    const data = await mgmtApi("/api/management/events?" + params.toString());
    renderEventList($("mgmtEventList"), data.items || []);
    updateNotifyBadge(data.unread);
    const from = data.total ? data.offset + 1 : 0;
    const to = data.offset + (data.items || []).length;
    $("mgmtEventPage").textContent = from + "–" + to + " of " + data.total;
  } catch (error) {
    mgmtEmpty($("mgmtEventList"), error.message);
  }
}

/* ---------------------------- backups ---------------------------- */

function mgmtBytes(value) {
  const bytes = Number(value || 0);
  if (bytes >= 1048576) return (bytes / 1048576).toFixed(2) + " MB";
  if (bytes >= 1024) return (bytes / 1024).toFixed(1) + " KB";
  return bytes + " B";
}

async function refreshBackups() {
  try {
    const [status, backups] = await Promise.all([
      mgmtApi("/api/management/status"),
      mgmtApi("/api/management/backups")
    ]);
    $("mgmtIntegrity").textContent = status.integrity.ok ? "Healthy" : "Needs attention";
    $("mgmtIntegrity").className = status.integrity.ok ? "positive" : "negative";
    $("mgmtSchema").textContent = "v" + status.schema_version;
    $("mgmtDbSize").textContent = mgmtBytes(status.integrity.size);
    const target = $("mgmtBackupList");
    target.replaceChildren();
    if (!backups.items.length) {
      mgmtEmpty(target, "No backups yet. Create one below.");
      return;
    }
    backups.items.forEach(backup => {
      const card = mgmtNode("div", "mgmt-card compact");
      const head = mgmtNode("div", "mgmt-card-head");
      const title = mgmtNode("div", "mgmt-card-title");
      title.append(mgmtNode("b", "", backup.name));
      title.append(mgmtNode("small", "", mgmtWhen(backup.created_at) + " · " + mgmtBytes(backup.size)));
      head.append(title);
      const restore = mgmtNode("button", "mini-button danger", "Restore");
      restore.dataset.restore = backup.name;
      head.append(restore);
      card.append(head);
      target.append(card);
    });
  } catch (error) {
    mgmtEmpty($("mgmtBackupList"), error.message);
    $("mgmtIntegrity").textContent = "Unavailable";
  }
}

/* ---------------------------- node / network ---------------------------- */

async function refreshNetworkMgmt() {
  try {
    const data = await mgmtApi("/api/management/network");
    $("mgmtNodeRpc").textContent = data.online ? "Online" : "Offline";
    $("mgmtPeers").textContent = mgmtInt(data.peer_count);
    $("mgmtChain").textContent = (data.chain && data.chain.chain) || "—";
    $("mgmtMempool").textContent = mgmtInt((data.mempool && data.mempool.size) || 0);
    $("mgmtNetworkHash").textContent =
      data.network_hashrate == null ? "—" : Number(data.network_hashrate).toLocaleString() + " H/s";
    $("mgmtIndex").textContent = data.capabilities.address_index ? "Enabled" : "Disabled";
    const peers = $("mgmtPeerList");
    peers.replaceChildren();
    if (!data.peers.length) {
      mgmtEmpty(peers, "No peer connections.");
    } else {
      data.peers.forEach(peer => {
        const card = mgmtNode("div", "mgmt-card compact");
        const head = mgmtNode("div", "mgmt-card-head");
        const title = mgmtNode("div", "mgmt-card-title");
        title.append(mgmtNode("b", "", peer.addr || "Peer"));
        title.append(mgmtNode("small", "", (peer.inbound ? "Inbound" : "Outbound") + " · " + (peer.subver || "unknown client")));
        head.append(title);
        head.append(mgmtBadge(peer.handshake_done ? "Ready" : "Handshaking", peer.handshake_done ? "active" : "warn"));
        card.append(head);
        const grid = mgmtNode("div", "mgmt-card-grid");
        mgmtLine(grid, "Start height", peer.start_height ?? "—");
        mgmtLine(grid, "Blocks in flight", peer.blocks_in_flight ?? "—");
        card.append(grid);
        peers.append(card);
      });
    }
    renderLimitations($("mgmtNetworkLimitations"), data.limitations || []);
  } catch (error) {
    mgmtEmpty($("mgmtPeerList"), error.message);
  }
}

/* ---------------------------- mining actions ---------------------------- */

function profileById(profileId) {
  return mgmt.profiles.find(profile => Number(profile.id) === Number(profileId));
}

async function startMgmtMining(profileId, threads) {
  if (!mgmt.loaded) await loadBootstrap();
  const profile = profileById(profileId);
  if (!profile) {
    toast("Choose a mining profile first.");
    return;
  }
  const count = Number(threads || profile.threads || 1);
  if (!Number.isInteger(count) || count < 1 || count > 1024) {
    toast("Enter a valid thread count.");
    return;
  }
  let info = null;
  try {
    info = await api("getmininginfo");
  } catch (error) {
    toast(error.message);
    return;
  }
  const target = profile.address;
  const switching = Boolean(info && info.mining && info.address && info.address !== target);
  if (switching) {
    const ok = confirm(
      "Switch the mining payout address?\n\n" +
      "From: " + info.address + "\n" +
      "To:   " + target + "\n\n" +
      "Future blocks will pay the new address. Already mined coins are not moved."
    );
    if (!ok) return;
  }
  try {
    await mgmtAction("mining.start", {
      profile_id: Number(profile.id),
      threads: count,
      confirm_switch: switching
    });
    toast(switching ? "Payout address switched." : "Mining started for " + profile.name + ".");
    await loadBootstrap();
    if ($("mineAddress")) $("mineAddress").value = target;
    await refreshMining();
    if ($("managementPage").classList.contains("active")) {
      await refreshDashboard();
    }
  } catch (error) {
    toast(error.message);
  }
}

async function stopMgmtMining() {
  if (!confirm("Stop background mining?")) return;
  try {
    await mgmtAction("mining.stop", {});
    toast("Mining stopped.");
    await refreshMining();
    if ($("managementPage").classList.contains("active")) {
      await refreshDashboard();
    }
  } catch (error) {
    toast(error.message);
  }
}

async function handleAddressAction(event) {
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const action = button.dataset.act;
  const addressId = Number(button.dataset.id || 0);
  const profileId = Number(button.dataset.profileId || 0);
  try {
    if (action === "rename") {
      const current = mgmt.addresses.find(address => Number(address.id) === addressId);
      const label = prompt("Address name", current ? current.label : "");
      if (!label || !label.trim()) return;
      await mgmtAction("address.rename", { address_id: addressId, label: label.trim() });
      toast("Address renamed.");
      await refreshAddresses();
      return;
    }
    if (action === "archive") {
      if (!confirm("Archive this address? Its history stays available and mining is not stopped automatically.")) return;
      const result = await mgmtAction("address.archive", { address_id: addressId, archived: true });
      toast(result.warning || "Address archived.");
      await refreshAddresses();
      return;
    }
    if (action === "restore") {
      await mgmtAction("address.restore", { address_id: addressId });
      toast("Address restored.");
      await refreshAddresses();
      return;
    }
    if (action === "sync") {
      button.disabled = true;
      button.textContent = "Syncing…";
      await mgmtAction("sync_address", { address_id: addressId });
      toast("Address refreshed.");
      await refreshAddresses();
      return;
    }
    if (action === "create-profile") {
      const current = mgmt.addresses.find(address => Number(address.id) === addressId);
      const name = prompt("New mining profile name", current ? current.label : "");
      if (!name || !name.trim()) return;
      const threads = Number(prompt("Threads for this profile", "1") || 1);
      await mgmtAction("profile.create", {
        address_id: addressId,
        name: name.trim(),
        threads,
        select: false
      });
      toast("Mining profile created.");
      await refreshAddresses();
      return;
    }
    if (action === "select-profile") {
      await mgmtAction("profile.select", { profile_id: profileId });
      toast("Profile selected.");
      await loadBootstrap();
      await refreshAddresses();
      return;
    }
    if (action === "mine-profile") {
      await startMgmtMining(profileId);
      return;
    }
    if (action === "ack-event") {
      const id = Number(button.dataset.id || 0);
      await mgmtAction("events.ack", { ids: [id] });
      await refreshEvents(false);
      return;
    }
    if (action === "import-discovered") {
      const address = button.dataset.address || "";
      const threads = Number($("mgmtAddressThreads").value || 1);
      await mgmtAction("address.import", {
        address,
        label: "",
        profile_name: "",
        threads,
        create_profile: true,
        allow_external: $("mgmtAllowExternal").checked
      });
      toast("Address imported.");
      await loadBootstrap();
      await refreshAddresses();
      await discoverAddresses();
      return;
    }
  } catch (error) {
    toast(error.message);
    if (button.isConnected) {
      button.disabled = false;
      button.textContent = action === "sync" ? "Sync" : button.textContent;
    }
  }
}

/* ---------------------------- wiring ---------------------------- */

document.querySelectorAll(".mgmt-tab").forEach(button => {
  button.addEventListener("click", () => setMgmtTab(button.dataset.mgmtTab));
});

document.querySelectorAll("[data-mgmt-jump]").forEach(button => {
  button.addEventListener("click", () => setMgmtTab(button.dataset.mgmtJump));
});

$("notifyBell").addEventListener("click", () => {
  navigate("managementPage");
  setMgmtTab("events");
});

$("mgmtSync").addEventListener("click", async () => {
  try {
    const result = await mgmtAction("sync", {});
    toast(result.ok ? "Node data synchronized." : "Node unreachable; saved data kept.");
    await loadBootstrap();
    await refreshDashboard();
    await refreshNotifications();
  } catch (error) {
    toast(error.message);
  }
});

$("mgmtStart").addEventListener("click", () => {
  startMgmtMining(Number($("mgmtProfileSelect").value), Number($("mgmtThreads").value));
});

$("mgmtStop").addEventListener("click", stopMgmtMining);
$("applyMineProfile").addEventListener("click", () => {
  startMgmtMining(Number($("mineProfileSelect").value), Number($("threads").value));
});

$("mgmtThreads").addEventListener("input", () => { $("mgmtThreads").dataset.touched = "1"; });
$("mineAddress").addEventListener("input", () => { $("mineAddress").dataset.touched = "1"; });
$("mgmtProfileSelect").addEventListener("change", () => {
  const profile = profileById($("mgmtProfileSelect").value);
  if (!profile) return;
  $("mgmtThreads").dataset.touched = "";
  $("mgmtThreads").value = profile.threads || 1;
});
$("mineProfileSelect").addEventListener("change", () => {
  const profile = profileById($("mineProfileSelect").value);
  if (!profile) return;
  if ($("threads")) $("threads").value = profile.threads || 1;
  if ($("mineAddress")) $("mineAddress").value = profile.address || "";
});
$("mgmtStatsRange").addEventListener("change", refreshMgmtStats);

$("mgmtImportAddress").addEventListener("click", importAddressFromForm);
$("mgmtDiscover").addEventListener("click", discoverAddresses);
$("mgmtDiscoverClose").addEventListener("click", () => { $("mgmtDiscoverPanel").hidden = true; });
$("mgmtRefreshAddresses").addEventListener("click", refreshAddresses);
$("mgmtAddressSearch").addEventListener("keydown", event => {
  if (event.key === "Enter") refreshAddresses();
});
$("mgmtIncludeArchived").addEventListener("change", refreshAddresses);
$("mgmtAddressList").addEventListener("click", handleAddressAction);
$("mgmtDiscoverList").addEventListener("click", handleAddressAction);
$("mgmtEventList").addEventListener("click", handleAddressAction);

$("mgmtRefreshSessions").addEventListener("click", () => refreshSessions(true));
$("mgmtSessionStatus").addEventListener("change", () => refreshSessions(true));
$("mgmtSessionPrev").addEventListener("click", () => {
  mgmt.sessionOffset = Math.max(0, mgmt.sessionOffset - 20);
  refreshSessions(false);
});
$("mgmtSessionNext").addEventListener("click", () => {
  mgmt.sessionOffset += 20;
  refreshSessions(false);
});

$("mgmtApplyPayouts").addEventListener("click", () => refreshPayouts(true));
$("mgmtRefreshPayouts").addEventListener("click", () => refreshPayouts(true));
$("mgmtPayoutPrev").addEventListener("click", () => {
  mgmt.payoutOffset = Math.max(0, mgmt.payoutOffset - mgmt.payoutLimit);
  refreshPayouts(false);
});
$("mgmtPayoutNext").addEventListener("click", () => {
  mgmt.payoutOffset += mgmt.payoutLimit;
  refreshPayouts(false);
});

$("mgmtRunReport").addEventListener("click", runReport);
$("mgmtRefreshEvents").addEventListener("click", () => refreshEvents(true));
$("mgmtEventSeverity").addEventListener("change", () => refreshEvents(true));
$("mgmtEventFilter").addEventListener("keydown", event => {
  if (event.key === "Enter") refreshEvents(true);
});
$("mgmtEventUnread").addEventListener("change", () => refreshEvents(true));
$("mgmtEventPrev").addEventListener("click", () => {
  mgmt.eventOffset = Math.max(0, mgmt.eventOffset - 20);
  refreshEvents(false);
});
$("mgmtEventNext").addEventListener("click", () => {
  mgmt.eventOffset += 20;
  refreshEvents(false);
});
$("mgmtAckAll").addEventListener("click", async () => {
  try {
    const result = await mgmtAction("events.ack", { all: true });
    updateNotifyBadge(result.unread);
    toast("Marked " + result.updated + " event(s) read.");
    await refreshEvents(true);
  } catch (error) {
    toast(error.message);
  }
});

$("mgmtCreateBackup").addEventListener("click", async () => {
  try {
    const backup = await mgmtAction("backup.create", { reason: "manual" });
    toast("Backup created: " + backup.name);
    await refreshBackups();
  } catch (error) {
    toast(error.message);
  }
});
$("mgmtCheckIntegrity").addEventListener("click", async () => {
  try {
    const result = await mgmtAction("integrity.check", {});
    toast(result.ok ? "Database integrity check passed." : "Integrity check failed: " + result.messages.slice(0, 2).join("; "));
    await refreshBackups();
  } catch (error) {
    toast(error.message);
  }
});
$("mgmtRefreshBackups").addEventListener("click", refreshBackups);
$("mgmtBackupList").addEventListener("click", async event => {
  const button = event.target.closest("button[data-restore]");
  if (!button) return;
  const name = button.dataset.restore;
  const typed = prompt(
    "Restoring replaces the management database (wallet, chain and keys are never touched).\n\n" +
    "A pre-restore backup is created first.\n\nType RESTORE to continue:"
  );
  if (typed !== "RESTORE") return;
  try {
    button.disabled = true;
    await mgmtAction("backup.restore", { name, confirm: "RESTORE" });
    toast("Management database restored from " + name + ".");
    await loadBootstrap();
    await refreshBackups();
    await refreshNotifications();
  } catch (error) {
    toast(error.message);
    button.disabled = false;
  }
});
$("mgmtRefreshNetwork").addEventListener("click", refreshNetworkMgmt);

$("mgmtExportAddresses").addEventListener("click", () => {
  const params = new URLSearchParams();
  if ($("mgmtAddressSearch").value.trim()) params.set("search", $("mgmtAddressSearch").value.trim());
  if ($("mgmtIncludeArchived").checked) params.set("include_archived", "1");
  mgmtDownload("/api/management/export/addresses.csv?" + params.toString(), "bound-addresses.csv")
    .catch(error => toast(error.message));
});
$("mgmtExportSessions").addEventListener("click", () => {
  const params = new URLSearchParams();
  if ($("mgmtSessionStatus").value) params.set("status", $("mgmtSessionStatus").value);
  mgmtDownload("/api/management/export/sessions.csv?" + params.toString(), "bound-sessions.csv")
    .catch(error => toast(error.message));
});
$("mgmtExportPayouts").addEventListener("click", () => {
  mgmtDownload("/api/management/export/payouts.csv?" + payoutFilterParams(100000, 0).toString(), "bound-payouts.csv")
    .catch(error => toast(error.message));
});
$("mgmtExportReport").addEventListener("click", () => {
  defaultReportDates();
  const params = new URLSearchParams({
    date_from: $("mgmtReportFrom").value,
    date_to: $("mgmtReportTo").value
  });
  if ($("mgmtReportAddress").value) params.set("address_id", $("mgmtReportAddress").value);
  mgmtDownload("/api/management/export/payouts.csv?" + params.toString(), "bound-report.csv")
    .catch(error => toast(error.message));
});
$("mgmtExportEvents").addEventListener("click", () => {
  const params = new URLSearchParams();
  if ($("mgmtEventSeverity").value) params.set("severity", $("mgmtEventSeverity").value);
  if ($("mgmtEventFilter").value.trim()) params.set("search", $("mgmtEventFilter").value.trim());
  mgmtDownload("/api/management/export/events.csv?" + params.toString(), "bound-events.csv")
    .catch(error => toast(error.message));
});

document.addEventListener("click", async event => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  try {
    await navigator.clipboard.writeText(button.dataset.copy || "");
    toast("Copied.");
  } catch {
    toast("Clipboard unavailable. Copy manually.");
  }
});
