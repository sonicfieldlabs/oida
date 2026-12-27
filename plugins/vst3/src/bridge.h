#pragma once
#include "json.hpp"
#include <atomic>
#include <chrono>
#include <span>

namespace oida {
using Json = nlohmann::json;
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;

struct Reply {
    bool ok = false;
    int ticketSeconds = 120;
    std::string error, session, ticket, reading, outcome, evidence, model;
    Json catalog = Json::object();
};
struct Stop {
    const std::atomic<uint64_t>* token = nullptr;
    uint64_t expected = 0;
    bool operator()() const { return token && token->load() != expected; }
};
std::string text(const Json&, const char* key, size_t limit = 512);
enum class ModelKind { Local, External, Unavailable };
ModelKind modelKind(const Json& row);
std::string uniqueId();
std::string encode(std::span<const float> samples);
Reply exchange(Json request, Stop stop, std::chrono::milliseconds timeout);
} // namespace oida
