// CRC-32C (Castagnoli, reflected polynomial 0x82F63B78).
// Thread-safe: pure function over a constant table.
#pragma once

#include <cstddef>
#include <cstdint>

namespace epigram {

// Standard CRC-32C. Start with crc = 0; pass the previous result to continue incrementally.
uint32_t crc32c(uint32_t crc, const void* data, size_t len) noexcept;

// CRC-32C of A followed by B, from crc_a = crc32c(0, A), crc_b = crc32c(0, B) and len_b = size of B (zlib's
// crc32_combine). O(log len_b), no data read: lets a scan get the CRC of any byte range from a few prefix CRCs.
uint32_t crc32c_combine(uint32_t crc_a, uint32_t crc_b, uint64_t len_b) noexcept;

}  // namespace epigram
