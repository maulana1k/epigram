#include "epigram/prefix_cache.hpp"

#include <algorithm>

namespace epigram {

PrefixCache::PrefixCache(int32_t first_slot_seq, int32_t slots, int32_t block_tokens)
    : first_(first_slot_seq), block_(block_tokens > 0 ? block_tokens : 1), slots_(static_cast<size_t>(std::max(slots, 0))) {}

size_t PrefixCache::covered(const Slot& s, std::string_view scope, std::span<const int32_t> tokens) {
  if (!s.used || s.scope != scope) return 0;
  const size_t n = std::min(s.tokens.size(), tokens.size());
  size_t k = 0;
  while (k < n && s.tokens[k] == tokens[k]) ++k;
  return k;
}

PrefixCache::Slot* PrefixCache::oldest(bool short_only) {
  Slot* best = nullptr;
  for (auto& s : slots_) {
    if (!s.used || (short_only && !is_short(s.tokens.size()))) continue;
    if (best == nullptr || s.last_used < best->last_used) best = &s;
  }
  return best;
}

PrefixHit PrefixCache::lookup(std::string_view scope, std::span<const int32_t> tokens) {
  size_t best = 0;
  Slot* best_slot = nullptr;
  for (auto& s : slots_) {
    const size_t k = covered(s, scope, tokens);
    if (k == 0) continue;
    if (k > best || (k == best && s.last_used > best_slot->last_used)) {
      best = k;
      best_slot = &s;
    }
  }
  if (best_slot == nullptr) return {};
  best_slot->last_used = ++clock_;
  return PrefixHit{first_ + static_cast<int32_t>(best_slot - slots_.data()), static_cast<int32_t>(best)};
}

std::optional<int32_t> PrefixCache::offer(std::string_view scope, std::span<const int32_t> tokens,
                                          int32_t* out_tokens) {
  if (out_tokens != nullptr) *out_tokens = 0;
  if (slots_.empty() || tokens.empty()) return std::nullopt;
  const auto block = static_cast<size_t>(block_);
  Slot* target = nullptr;  // the longest slot this prompt continues
  Slot* free_slot = nullptr;
  size_t n_short = 0;
  for (auto& s : slots_) {
    if (!s.used) {
      if (free_slot == nullptr) free_slot = &s;
      continue;
    }
    const size_t len = s.tokens.size();
    if (is_short(len)) ++n_short;
    const size_t k = covered(s, scope, tokens);
    if (k == tokens.size()) {
      // Already cached (this prompt is a prefix of the slot's): nothing new to store.
      s.last_used = ++clock_;
      return std::nullopt;
    }
    // A short slot has no whole block: it must match completely, or every prompt that starts with the same chat
    // template would replace it.
    const size_t needed = is_short(len) ? len : len / block * block;
    if (k >= needed && (target == nullptr || len > target->tokens.size())) target = &s;
  }
  if (target == nullptr && is_short(tokens.size()) && n_short >= std::max<size_t>(1, slots_.size() / 2)) {
    target = oldest(true);
  }
  if (target == nullptr) target = free_slot != nullptr ? free_slot : oldest(false);
  target->used = true;
  target->scope.assign(scope.data(), scope.size());
  target->tokens.assign(tokens.begin(), tokens.end());
  target->last_used = ++clock_;
  if (out_tokens != nullptr) *out_tokens = static_cast<int32_t>(tokens.size());
  return first_ + static_cast<int32_t>(target - slots_.data());
}

std::optional<int32_t> PrefixCache::evict_lru() {
  Slot* s = oldest(false);
  if (s == nullptr) return std::nullopt;
  *s = Slot{};
  return first_ + static_cast<int32_t>(s - slots_.data());
}

}  // namespace epigram
