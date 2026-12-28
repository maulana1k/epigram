#include <cstdint>
#include <string_view>
#include <vector>

#include "check.hpp"
#include "epigram/prefix_cache.hpp"

using epigram::PrefixCache;

namespace {

std::vector<int32_t> seq_tokens(int32_t n, int32_t base) {
  std::vector<int32_t> v;
  for (int32_t i = 0; i < n; ++i) v.push_back(base + i * 7);
  return v;
}

// A shared "system prompt" of `sys` tokens followed by a `q`-token "question" built from `qbase`.
std::vector<int32_t> sys_and_question(int32_t sys, int32_t q, int32_t qbase) {
  auto v = seq_tokens(sys, 1);
  for (int32_t i = 0; i < q; ++i) v.push_back(qbase + i);
  return v;
}

}  // namespace

EPIGRAM_TEST(prefix_lookup_miss_on_empty) {
  PrefixCache c(16, 4, 64);
  const auto t = seq_tokens(200, 1);
  const auto h = c.lookup("tenant-a", t);
  CHECK_EQ(h.slot_seq, -1);
  CHECK_EQ(h.tokens, 0);
  CHECK_EQ(c.lookup("tenant-a", {}).tokens, 0);
}

EPIGRAM_TEST(prefix_offer_then_hit) {
  PrefixCache c(16, 4, 64);
  const auto t = seq_tokens(200, 1);  // 3 full blocks
  int32_t n = 0;
  const auto slot = c.offer("tenant-a", t, &n);
  CHECK(slot.has_value());
  CHECK(*slot >= 16 && *slot < 20);
  CHECK_EQ(n, 200);  // the whole prompt, partial last block included
  // Same prompt: the whole cached prompt.
  auto h = c.lookup("tenant-a", t);
  CHECK_EQ(h.slot_seq, *slot);
  CHECK_EQ(h.tokens, 200);
  // A prompt that differs at token 150: two whole blocks, then the 22 equal tokens of the third.
  auto other = t;
  other[150] = 99999;
  h = c.lookup("tenant-a", other);
  CHECK_EQ(h.slot_seq, *slot);
  CHECK_EQ(h.tokens, 150);
  // Longer prompt with the same start: the whole cached 200.
  auto longer = seq_tokens(400, 1);
  h = c.lookup("tenant-a", longer);
  CHECK_EQ(h.tokens, 200);
  // Offering the same prompt again caches nothing new.
  int32_t n2 = -1;
  CHECK(!c.offer("tenant-a", t, &n2).has_value());
  // A longer prompt extends the chain, reusing the slot whose chain is its prefix.
  int32_t n3 = 0;
  const auto slot3 = c.offer("tenant-a", longer, &n3);
  CHECK(slot3.has_value());
  CHECK_EQ(*slot3, *slot);
  CHECK_EQ(n3, 400);
  CHECK_EQ(c.lookup("tenant-a", longer).tokens, 400);
}

EPIGRAM_TEST(prefix_short_prompt_cached) {
  PrefixCache c(16, 4, 64);
  int32_t n = -1;
  // Shorter than one block: cached whole, reused as far as the prompts agree.
  const auto slot = c.offer("t", seq_tokens(40, 1), &n);
  CHECK(slot.has_value());
  CHECK_EQ(n, 40);
  CHECK_EQ(c.lookup("t", seq_tokens(40, 1)).tokens, 40);
  CHECK_EQ(c.lookup("t", seq_tokens(40, 1)).slot_seq, *slot);
  CHECK_EQ(c.lookup("t", seq_tokens(25, 1)).tokens, 25);
  CHECK_EQ(c.lookup("t", seq_tokens(200, 1)).tokens, 40);
  auto other = seq_tokens(40, 1);
  other[0] = 99999;
  CHECK_EQ(c.lookup("t", other).slot_seq, -1);
  // The empty prompt is never cached, a repeat stores nothing new.
  CHECK(!c.offer("t", {}, &n).has_value());
  CHECK(!c.offer("t", seq_tokens(40, 1), &n).has_value());
  // A long cached prompt serves a short one that is its start.
  CHECK(c.offer("t", seq_tokens(100, 5000), &n).has_value());
  CHECK_EQ(c.lookup("t", seq_tokens(63, 5000)).tokens, 63);
}

EPIGRAM_TEST(prefix_short_prompts_with_same_start_keep_own_slots) {
  PrefixCache c(16, 8, 64);
  int32_t n = 0;
  // Three prompts that share a 20-token chat template start and then differ: none replaces another.
  const auto a = sys_and_question(20, 15, 100000);
  const auto b = sys_and_question(20, 15, 200000);
  const auto d = sys_and_question(20, 15, 300000);
  const auto sa = c.offer("t", a, &n);
  const auto sb = c.offer("t", b, &n);
  CHECK(sa.has_value() && sb.has_value());
  CHECK(*sa != *sb);
  CHECK_EQ(c.lookup("t", d).tokens, 20);
  CHECK_EQ(c.lookup("t", a).tokens, 35);
  CHECK_EQ(c.lookup("t", b).tokens, 35);
  // The next turn of a continues all of a, so it takes a's slot.
  auto longer = a;
  for (int32_t i = 0; i < 60; ++i) longer.push_back(400000 + i);
  const auto s2 = c.offer("t", longer, &n);
  CHECK(s2.has_value());
  CHECK_EQ(*s2, *sa);
  CHECK_EQ(c.lookup("t", a).tokens, 35);
  CHECK_EQ(c.lookup("t", b).tokens, 35);
}

EPIGRAM_TEST(prefix_short_prompts_take_at_most_half_the_slots) {
  PrefixCache c(16, 4, 64);
  int32_t n = 0;
  const auto l1 = seq_tokens(100, 1000000);
  const auto l2 = seq_tokens(100, 2000000);
  CHECK(c.offer("t", l1, &n).has_value());
  CHECK(c.offer("t", l2, &n).has_value());
  // Many short prompts, all newer than the long ones: they replace each other, never the long ones.
  for (int32_t i = 0; i < 20; ++i) CHECK(c.offer("t", seq_tokens(30, 10000 * (i + 1)), &n).has_value());
  CHECK_EQ(c.lookup("t", l1).tokens, 100);
  CHECK_EQ(c.lookup("t", l2).tokens, 100);
  CHECK_EQ(c.lookup("t", seq_tokens(30, 200000)).tokens, 30);
  CHECK_EQ(c.lookup("t", seq_tokens(30, 190000)).tokens, 30);
  CHECK_EQ(c.lookup("t", seq_tokens(30, 180000)).tokens, 0);
  // A long prompt may take any slot.
  CHECK(c.offer("t", seq_tokens(100, 3000000), &n).has_value());
  CHECK(c.offer("t", seq_tokens(100, 4000000), &n).has_value());
  CHECK_EQ(c.lookup("t", seq_tokens(100, 3000000)).tokens, 100);
}

EPIGRAM_TEST(prefix_short_prompt_tenant_isolated) {
  PrefixCache c(16, 4, 64);
  int32_t n = 0;
  const auto p = seq_tokens(12, 7);
  const auto sa = c.offer("tenant-a", p, &n);
  CHECK(sa.has_value());
  // Neither another tenant nor the shared scope, nor a scope that only starts the same, gets a single token of it.
  for (const char* scope : {"tenant-b", "", "tenant-", "tenant-aa", "public:"}) {
    CHECK_EQ(c.lookup(scope, p).slot_seq, -1);
    CHECK_EQ(c.lookup(scope, p).tokens, 0);
  }
  // Scopes are compared with their length: a NUL byte does not end them.
  CHECK_EQ(c.lookup(std::string_view("tenant-a\0b", 10), p).slot_seq, -1);
  // The same prompt of another tenant gets its own slot, also when it continues tenant-a's prompt.
  const auto sb = c.offer("tenant-b", seq_tokens(20, 7), &n);
  CHECK(sb.has_value());
  CHECK(*sb != *sa);
  CHECK_EQ(c.lookup("tenant-a", seq_tokens(20, 7)).tokens, 12);
  CHECK_EQ(c.lookup("tenant-b", seq_tokens(20, 7)).tokens, 20);
}

EPIGRAM_TEST(prefix_scope_isolation) {
  PrefixCache c(16, 4, 64);
  const auto t = seq_tokens(130, 5);
  int32_t n = 0;
  CHECK(c.offer("tenant-a", t, &n).has_value());
  CHECK_EQ(c.lookup("tenant-a", t).tokens, 130);
  const auto h = c.lookup("tenant-b", t);
  CHECK_EQ(h.slot_seq, -1);
  CHECK_EQ(h.tokens, 0);
  CHECK_EQ(c.lookup("", t).tokens, 0);
  // tenant-b caches the same tokens in its own slot.
  const auto sb = c.offer("tenant-b", t, &n);
  CHECK(sb.has_value());
  CHECK(*sb != c.lookup("tenant-a", t).slot_seq);
  CHECK_EQ(c.lookup("tenant-b", t).slot_seq, *sb);
}

EPIGRAM_TEST(prefix_shared_scope_hits_across_tenants) {
  PrefixCache c(16, 4, 64);
  const auto t = seq_tokens(256, 3);
  int32_t n = 0;
  const auto slot = c.offer("", t, &n);  // shared_prefix: scope ""
  CHECK(slot.has_value());
  // Every request using the shared scope hits, whichever tenant sent it.
  for (int i = 0; i < 3; ++i) {
    const auto h = c.lookup("", t);
    CHECK_EQ(h.slot_seq, *slot);
    CHECK_EQ(h.tokens, 256);
  }
  // Tenant-scoped lookups do not see the shared entry.
  CHECK_EQ(c.lookup("tenant-a", t).tokens, 0);
}

EPIGRAM_TEST(prefix_lru_eviction) {
  PrefixCache c(10, 2, 64);
  const auto a = seq_tokens(64, 1000);
  const auto b = seq_tokens(64, 2000);
  const auto d = seq_tokens(64, 3000);
  int32_t n = 0;
  const auto sa = c.offer("t", a, &n);
  const auto sb = c.offer("t", b, &n);
  CHECK(sa.has_value() && sb.has_value());
  CHECK(*sa != *sb);
  CHECK_EQ(c.lookup("t", a).tokens, 64);  // a is now most recently used
  const auto sd = c.offer("t", d, &n);    // evicts b
  CHECK(sd.has_value());
  CHECK_EQ(*sd, *sb);
  CHECK_EQ(c.lookup("t", b).tokens, 0);
  CHECK_EQ(c.lookup("t", a).tokens, 64);
  CHECK_EQ(c.lookup("t", d).tokens, 64);
  // Eviction under KV pressure, one slot per call, the least recently used first.
  CHECK(c.evict_lru() == sa);
  CHECK_EQ(c.lookup("t", a).tokens, 0);
  CHECK_EQ(c.lookup("t", d).tokens, 64);
  CHECK(c.evict_lru() == sd);
  CHECK(!c.evict_lru().has_value());
}

// ------------------------------------------------------------------ partial last block (decision A12)

EPIGRAM_TEST(test_prefix_cache_partial_tail_reused) {
  PrefixCache c(16, 4, 64);
  const auto p1 = sys_and_question(1515, 12, 900000);  // 1,527 tokens: 23 whole blocks + a 55-token tail
  int32_t n = 0;
  const auto slot = c.offer("tenant-a", p1, &n);
  CHECK(slot.has_value());
  CHECK_EQ(n, 1527);
  // Exact repeat: every token, so the engine re-decodes only the last one.
  auto h = c.lookup("tenant-a", p1);
  CHECK_EQ(h.slot_seq, *slot);
  CHECK_EQ(h.tokens, 1527);
  // Same system prompt, different question: the common 1,515 tokens, not just the 1,472 of whole blocks.
  const auto p2 = sys_and_question(1515, 9, 800000);
  h = c.lookup("tenant-a", p2);
  CHECK_EQ(h.slot_seq, *slot);
  CHECK_EQ(h.tokens, 1515);
  // A prompt that is a prefix of the cached one, ending inside the tail.
  const std::vector<int32_t> shorter(p1.begin(), p1.begin() + 1500);
  CHECK_EQ(c.lookup("tenant-a", shorter).tokens, 1500);
  // Offering the repeat or a prefix of it stores nothing new.
  int32_t n2 = -1;
  CHECK(!c.offer("tenant-a", p1, &n2).has_value());
  CHECK_EQ(n2, 0);
  CHECK(!c.offer("tenant-a", shorter, &n2).has_value());
  // The other question replaces the tail in the same slot (its whole blocks are a prefix), keeping slots free.
  const auto s2 = c.offer("tenant-a", p2, &n2);
  CHECK(s2.has_value());
  CHECK_EQ(*s2, *slot);
  CHECK_EQ(n2, 1524);
  CHECK_EQ(c.lookup("tenant-a", p2).tokens, 1524);
  CHECK_EQ(c.lookup("tenant-a", p1).tokens, 1515);
}

EPIGRAM_TEST(test_partial_tail_tenant_isolated) {
  PrefixCache c(16, 4, 64);
  const auto pa = sys_and_question(128, 20, 500000);  // tenant-a: 2 blocks + its tail
  const auto pb = sys_and_question(128, 30, 600000);  // tenant-b: same blocks, another tail
  int32_t n = 0;
  const auto sa = c.offer("tenant-a", pa, &n);
  CHECK(sa.has_value());
  // Another tenant, or the shared scope, never sees tenant-a's blocks or tail.
  CHECK_EQ(c.lookup("tenant-b", pa).slot_seq, -1);
  CHECK_EQ(c.lookup("tenant-b", pa).tokens, 0);
  CHECK_EQ(c.lookup("", pa).tokens, 0);
  const auto sb = c.offer("tenant-b", pb, &n);
  CHECK(sb.has_value());
  CHECK(*sb != *sa);  // tenant-a's slot is not "a prefix slot" for tenant-b
  // tenant-a asking for tenant-b's prompt gets its own blocks only, never tenant-b's tail.
  auto h = c.lookup("tenant-a", pb);
  CHECK_EQ(h.slot_seq, *sa);
  CHECK_EQ(h.tokens, 128);
  h = c.lookup("tenant-b", pb);
  CHECK_EQ(h.slot_seq, *sb);
  CHECK_EQ(h.tokens, 158);
  h = c.lookup("tenant-a", pa);
  CHECK_EQ(h.slot_seq, *sa);
  CHECK_EQ(h.tokens, 148);
  // Both tenants offering the same exact prompt keep separate entries.
  CHECK(c.offer("tenant-b", pa, &n).has_value());
  CHECK_EQ(c.lookup("tenant-b", pa).slot_seq, *sb);
  CHECK_EQ(c.lookup("tenant-a", pa).slot_seq, *sa);
}

EPIGRAM_TEST(test_partial_tail_eviction) {
  PrefixCache c(10, 2, 64);
  const auto a = sys_and_question(64, 10, 100000);  // 1 block + 10-token tail
  const auto x = seq_tokens(128, 5000);
  int32_t n = 0;
  const auto sa = c.offer("t", a, &n);
  const auto sx = c.offer("t", x, &n);
  CHECK(sa.has_value() && sx.has_value());
  CHECK(*sa != *sx);
  CHECK_EQ(c.lookup("t", a).tokens, 74);  // a is now most recently used
  // b's whole blocks start with a's whole block: b takes a's slot and a's tail is dropped (only the tail is lost).
  const auto b = sys_and_question(128, 5, 200000);
  const auto sb = c.offer("t", b, &n);
  CHECK(sb.has_value());
  CHECK_EQ(*sb, *sa);
  CHECK_EQ(n, 133);
  auto h = c.lookup("t", a);
  CHECK_EQ(h.slot_seq, *sa);
  CHECK_EQ(h.tokens, 64);
  CHECK_EQ(c.lookup("t", b).tokens, 133);  // b is now most recently used
  CHECK_EQ(c.lookup("t", x).tokens, 128);
  CHECK_EQ(c.lookup("t", b).tokens, 133);
  // LRU: an unrelated prompt evicts x's slot.
  const auto d = sys_and_question(0, 100, 7000);  // 1 block + 36-token tail, shares nothing
  const auto sd = c.offer("t", d, &n);
  CHECK(sd.has_value());
  CHECK_EQ(*sd, *sx);
  CHECK_EQ(c.lookup("t", x).tokens, 0);
  CHECK_EQ(c.lookup("t", d).tokens, 100);
  // Eviction drops the blocks and the tail.
  CHECK_EQ(c.lookup("t", b).tokens, 133);  // b is now most recently used
  CHECK(c.evict_lru() == sd);
  CHECK_EQ(c.lookup("t", d).slot_seq, -1);
  CHECK_EQ(c.lookup("t", d).tokens, 0);
  CHECK_EQ(c.lookup("t", b).tokens, 133);
  CHECK(c.evict_lru() == sb);
  CHECK_EQ(c.lookup("t", a).tokens, 0);
  CHECK_EQ(c.lookup("t", b).tokens, 0);
  // An evicted slot is free again and takes the next offer.
  const auto sa2 = c.offer("t", a, &n);
  CHECK(sa2.has_value());
  CHECK_EQ(n, 74);
  CHECK_EQ(c.lookup("t", a).tokens, 74);
}

EPIGRAM_TEST(test_extend_prompt_reuses_tail) {
  PrefixCache c(16, 4, 64);
  const auto p = seq_tokens(100, 1);  // 1 block + 36-token tail
  int32_t n = 0;
  const auto slot = c.offer("t", p, &n);
  CHECK(slot.has_value());
  // The next turn extends the prompt: the whole cached prompt, tail included, is reused.
  const auto longer = seq_tokens(170, 1);
  auto h = c.lookup("t", longer);
  CHECK_EQ(h.slot_seq, *slot);
  CHECK_EQ(h.tokens, 100);
  // Offering the extended prompt replaces the shorter entry in the same slot.
  const auto s2 = c.offer("t", longer, &n);
  CHECK(s2.has_value());
  CHECK_EQ(*s2, *slot);
  CHECK_EQ(n, 170);
  CHECK_EQ(c.lookup("t", longer).tokens, 170);
  CHECK_EQ(c.lookup("t", p).tokens, 100);  // the shorter prompt is a prefix of the cached one
  CHECK_EQ(c.lookup("t", seq_tokens(300, 1)).tokens, 170);
}
