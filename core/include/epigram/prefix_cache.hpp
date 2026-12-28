// Prefix cache index for the engine: which reserved KV sequence slot holds the longest cached prefix of a
// prompt. Holds metadata only; the scheduler moves the KV cells.
//
// A slot keeps the scope (tenant id, or "" for shared_prefix) and the tokens of one finished prompt. A hit is the
// longest common start of a new prompt and a slot of the same scope, compared token by token: the KV cell of a token
// depends only on the tokens before it, so any common start is reusable, as in llama-server's cache_prompt. Scopes
// and tokens are compared exactly, not by hash, so there is no collision that could return another tenant's prefix.
// Prompts shorter than one block (block_tokens) are cheap to compute again. They are cached too, but they hold at most
// half of the slots, so many short prompts never push out all the long ones.
// Thread-safety: none; used only by the scheduler thread.
#pragma once

#include <cstdint>
#include <optional>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace epigram {

struct PrefixHit {
  int32_t slot_seq = -1;
  int32_t tokens = 0;
};

class PrefixCache {
 public:
  PrefixCache(int32_t first_slot_seq, int32_t slots, int32_t block_tokens);
  // Longest common start of `tokens` and a cached prompt of `scope`, from one token up. Ties go to the most recently
  // used slot. Marks the slot used. hit.tokens may equal tokens.size(); the caller still re-decodes at least the last
  // prompt token.
  PrefixHit lookup(std::string_view scope, std::span<const int32_t> tokens);
  // After a sequence finishes: records its prompt and returns the slot, with *out_tokens = tokens.size(). Nothing is
  // stored when the prompt is empty or the start of a cached prompt of the scope. The slot is, in this order: the one
  // of the same scope this prompt continues (it starts with that slot's whole blocks, so only its partial last block
  // is lost, or with all of that slot's tokens when the slot is shorter than a block); for a short prompt, the least
  // recently used short slot when short prompts hold half of the slots; a free one; the least recently used one. The
  // scheduler then copies KV [0, *out_tokens) from the finished sequence into that slot (after clearing the slot)
  // before removing the sequence.
  std::optional<int32_t> offer(std::string_view scope, std::span<const int32_t> tokens, int32_t* out_tokens);
  // Forgets the least recently used slot and returns it, nullopt when the cache is empty. The scheduler clears its KV
  // cells.
  std::optional<int32_t> evict_lru();

 private:
  struct Slot {
    bool used = false;
    std::string scope;
    std::vector<int32_t> tokens;  // the whole cached prompt
    uint64_t last_used = 0;
  };

  bool is_short(size_t n_tokens) const noexcept { return n_tokens < static_cast<size_t>(block_); }
  // Length of the common start of the slot's prompt and `tokens`; 0 if the slot is free or the scope differs.
  static size_t covered(const Slot& s, std::string_view scope, std::span<const int32_t> tokens);
  // The least recently used slot in use, or only among the short ones; nullptr if there is none.
  Slot* oldest(bool short_only);

  int32_t first_;
  int32_t block_;
  std::vector<Slot> slots_;
  uint64_t clock_ = 0;
};

}  // namespace epigram
