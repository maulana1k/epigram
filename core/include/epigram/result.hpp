// Status and Result<T>: error handling for epigram-core without exceptions on hot paths.
// Thread-safety: value types; distinct objects may be used from different threads freely.
#pragma once

#include <cassert>
#include <optional>
#include <string>
#include <utility>

namespace epigram {

enum class Code : int {
  Ok = 0,
  Invalid = -1,
  NoMem = -2,
  Full = -3,
  Empty = -4,
  Cancelled = -5,
  Corrupt = -6,
  Io = -7,
  NotFound = -8,
  Backend = -9,
};

// "Ok", "Invalid", ... ; "Unknown" for a value outside the enum.
inline const char* code_name(Code c) noexcept {
  switch (c) {
    case Code::Ok: return "Ok";
    case Code::Invalid: return "Invalid";
    case Code::NoMem: return "NoMem";
    case Code::Full: return "Full";
    case Code::Empty: return "Empty";
    case Code::Cancelled: return "Cancelled";
    case Code::Corrupt: return "Corrupt";
    case Code::Io: return "Io";
    case Code::NotFound: return "NotFound";
    case Code::Backend: return "Backend";
  }
  return "Unknown";
}

class Status {
 public:
  Status() noexcept = default;  // Ok
  Status(Code c, std::string msg) : code_(c), msg_(std::move(msg)) {}

  static Status ok() noexcept { return Status(); }
  bool is_ok() const noexcept { return code_ == Code::Ok; }
  Code code() const noexcept { return code_; }
  const std::string& message() const noexcept { return msg_; }

 private:
  Code code_ = Code::Ok;
  std::string msg_;
};

// Holds a T or a non-Ok Status.
template <class T>
class Result {
 public:
  Result(T value) : value_(std::move(value)) {}  // NOLINT(google-explicit-constructor)
  Result(Status error) : status_(std::move(error)) {  // NOLINT(google-explicit-constructor)
    // Precondition: !error.is_ok(). Keep the Result in a well-defined error state if violated.
    assert(!status_.is_ok());
    if (status_.is_ok()) status_ = Status(Code::Invalid, "Result constructed from an Ok status");
  }

  bool is_ok() const noexcept { return value_.has_value(); }

  // Precondition for value(): is_ok().
  T& value() & { return *value_; }
  T&& value() && { return std::move(*value_); }
  const T& value() const& { return *value_; }

  const Status& status() const noexcept { return status_; }

 private:
  std::optional<T> value_;
  Status status_;  // Ok while value_ is engaged
};

}  // namespace epigram
