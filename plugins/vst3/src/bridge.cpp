#include "bridge.h"
#include <bit>
#include <fcntl.h>
#include <poll.h>
#include <random>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

namespace oida {
std::string text(const Json& obj, const char* key, size_t limit) {
    auto v = obj.find(key);
    if (v == obj.end() || !v->is_string()) return {};
    const auto& s = v->get_ref<const std::string&>();
    return s.size() <= limit && s.find('\0') == s.npos ? s : "";
}

ModelKind modelKind(const Json& row) {
    const auto id = text(row, "id");
    const auto provider = text(row, "provider");
    const bool agent = provider == "codex" || provider == "antigravity";
    const bool external = row.value("remote", false) || !row.value("local", true) ||
                          text(row, "location") == "remote" || text(row, "scope") == "remote" || agent ||
                          id.starts_with("agent-");
    if (!row.value("available", true) || !row.value("qualified", true) || id.empty())
        return ModelKind::Unavailable;
    if (!external) return ModelKind::Local;
    if (!agent || !row.value("remote", false) || !row.value("qualified", false) ||
        row.value("local", false) || !id.starts_with("agent-") || id.size() < 72 || id.size() > 103 ||
        id[70] != '-' || id[71] < 'a' || id[71] > 'z' ||
        id.substr(6, 64).find_first_not_of("0123456789abcdef") != std::string::npos ||
        id.find_first_not_of("abcdefghijklmnopqrstuvwxyz0123456789_-", 71) != std::string::npos)
        return ModelKind::Unavailable;
    return ModelKind::External;
}

std::string uniqueId() {
    static constexpr char hex[] = "0123456789abcdef";
    std::random_device random;
    std::string id;
    for (int i = 0; i != 4; ++i) {
        auto x = random();
        for (int n = 0; n != 8; ++n, x >>= 4)
            id += hex[x & 15];
    }
    return id;
}

std::string encode(std::span<const float> samples) {
    static_assert(std::endian::native == std::endian::little && sizeof(float) == 4);
    static constexpr char alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    auto bytes = reinterpret_cast<const uint8_t*>(samples.data());
    size_t count = samples.size_bytes();
    std::string out(4 * ((count + 2) / 3), '=');
    for (size_t i = 0, j = 0; i < count; i += 3, j += 4) {
        unsigned word = unsigned(bytes[i]) << 16;
        if (i + 1 < count) word |= unsigned(bytes[i + 1]) << 8;
        if (i + 2 < count) word |= bytes[i + 2];
        out[j] = alphabet[word >> 18];
        out[j + 1] = alphabet[(word >> 12) & 63];
        if (i + 1 < count) out[j + 2] = alphabet[(word >> 6) & 63];
        if (i + 2 < count) out[j + 3] = alphabet[word & 63];
    }
    return out;
}

namespace {
struct Socket {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    ~Socket() {
        if (fd >= 0) close(fd);
    }
};
bool sameUser(int fd) {
#ifdef __APPLE__
    uid_t uid;
    gid_t gid;
    return getpeereid(fd, &uid, &gid) == 0 && uid == geteuid();
#else
    ucred peer{};
    socklen_t size = sizeof(peer);
    return getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &size) == 0 && peer.uid == geteuid();
#endif
}
Reply failure(const char* reason) {
    Reply reply;
    reply.error = reason;
    return reply;
}

Reply decode(const Json& request, const std::string& wire) {
    auto j = Json::parse(wire, nullptr, false);
    if (!j.is_object() || !j.contains("ok") || !j["ok"].is_boolean() || !j.contains("v") || j["v"] != 1)
        return failure("Invalid owner reply");
    for (auto key : {"operation_id", "instance_id"})
        if (!j.contains(key) || j[key] != request.at(key)) return failure("Unrelated owner reply");
    Reply r;
    r.ok = j["ok"];
    r.error = text(j, "error", 1024);
    r.outcome = text(j, "outcome");
    if (!r.ok) {
        if (r.error.empty()) r.error = "Withheld";
        return r;
    }
    auto op = text(request, "op");
    r.session = text(j, "session");
    r.ticket = text(j, "ticket");
    r.reading = text(j, "reading", 65536);
    r.evidence = text(j, "evidence", 32768);
    r.model = text(j, "model_id");
    if ((op == "discover" && r.session.empty()) || (op == "prepare" && r.ticket.empty()) ||
        (op == "listen" && r.reading.empty()))
        return failure("Incomplete owner reply");
    if (op == "prepare" && j.contains("expires_in")) {
        if (!j["expires_in"].is_number_integer() || j["expires_in"] < 1 || j["expires_in"] > 120)
            return failure("Invalid capture deadline");
        r.ticketSeconds = j["expires_in"];
    }
    if (op == "listen") {
        if ((r.outcome != "listened" && r.outcome != "partial") || r.model.empty() ||
            !j.contains("retention_allowed") || j["retention_allowed"] != false ||
            !j.contains("epoch") || j["epoch"] != request.at("epoch") ||
            !j.contains("start_sample") ||
            j["start_sample"] != (request.contains("start_sample") ? request.at("start_sample") : Json(nullptr)))
            return failure("Inconsistent listening receipt");
    }
    if (op == "discover") {
        r.catalog["identity_url"] = text(j, "identity_url");
        r.catalog["identity_active"] = j.contains("identity_active") && j["identity_active"] == true;
        r.catalog["identity_sha256"] = text(j, "identity_sha256");
        r.catalog["model_id"] = r.model;
        for (auto key : {"presets", "models", "modes"}) {
            auto& rows = r.catalog[key] = Json::array();
            if (!j.contains(key) || !j[key].is_array()) continue;
            for (const auto& row : j[key]) {
                if (rows.size() == 128) break;
                if (std::string_view(key) == "modes") {
                    if (row.is_string() && row.get_ref<const std::string&>().size() < 100)
                        rows.push_back(row);
                } else if (!text(row, "id").empty()) {
                    Json clean;
                    for (auto name :
                         {"id", "name", "state", "reason", "role", "provider", "scope", "location"})
                        clean[name] = text(row, name);
                    for (auto flag : {"ready", "remote", "available", "qualified", "local"})
                        if (row.contains(flag) && row[flag].is_boolean()) clean[flag] = row[flag];
                    if (std::string_view(key) == "models" && modelKind(clean) == ModelKind::Unavailable &&
                        (clean.value("remote", false) || text(clean, "id").starts_with("agent-") ||
                         !clean.value("local", true)))
                        continue;
                    rows.push_back(std::move(clean));
                }
            }
        }
    }
    return r;
}
} // namespace

Reply exchange(Json request, Stop stop, std::chrono::milliseconds timeout) {
    auto deadline = Clock::now() + timeout;
    const char* overridePath = std::getenv("OIDA_DAW_SOCKET");
    const char* home = std::getenv("HOME");
    std::string path = overridePath ? overridePath : home ? std::string(home) + "/.oida/daw.sock" : "";
    sockaddr_un addr{};
    struct stat st{};
    if (path.empty() || path[0] != '/' || path.size() >= sizeof(addr.sun_path) || lstat(path.c_str(), &st) ||
        !S_ISSOCK(st.st_mode) || st.st_uid != geteuid())
        return failure("Oída unavailable · check the local bridge");
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path.c_str(), path.size() + 1);
    Socket socket;
    int fd = socket.fd;
    if (fd < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) || fcntl(fd, F_SETFD, FD_CLOEXEC))
        return failure("Socket unavailable");
#ifdef __APPLE__
    int yes = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes))) return failure("Socket unavailable");
    constexpr int flags = 0;
#else
    constexpr int flags = MSG_NOSIGNAL;
#endif
    auto ready = [&](short events) {
        pollfd p{fd, events, 0};
        while (!stop() && Clock::now() < deadline) {
            int n = poll(&p, 1, 20);
            if (n > 0) return bool(p.revents & events);
            if (n < 0 && errno != EINTR) break;
        }
        return false;
    };
    if (connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) &&
        (errno != EINPROGRESS || !ready(POLLOUT)))
        return failure("Oída disconnected");
    if (!sameUser(fd)) return failure("Owner unavailable or different user");
    if (stop()) return failure("Stopped");
    std::string wire = request.dump();
    request.erase("audio");
    wire.push_back('\n');
    size_t sent = 0;
    while (sent < wire.size() && ready(POLLOUT)) {
        auto n = send(fd, wire.data() + sent, wire.size() - sent, flags);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        if (n <= 0) break;
        sent += size_t(n);
    }
    if (sent != wire.size()) return failure("Transfer interrupted");
    // Release the large base64 request before waiting for inference.
    std::string().swap(wire);
    while (ready(POLLIN)) {
        char buffer[8192];
        auto n = recv(fd, buffer, sizeof(buffer), 0);
        if (n < 0 && (errno == EINTR || errno == EAGAIN)) continue;
        if (n <= 0) break;
        wire.append(buffer, size_t(n));
        if (wire.size() > 256 * 1024) return failure("Owner reply too large");
        if (wire.find('\n') != wire.npos) return decode(request, wire);
    }
    return failure(stop() ? "Stopped" : "Owner reply lost · submission unknown");
}
} // namespace oida
