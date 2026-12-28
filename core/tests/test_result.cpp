#include <string>

#include "check.hpp"
#include "epigram/result.hpp"

using epigram::Code;
using epigram::Result;
using epigram::Status;

EPIGRAM_TEST(result_ok_holds_value) {
  Result<std::string> r(std::string("hello"));
  CHECK(r.is_ok());
  CHECK_EQ(r.value(), std::string("hello"));
  CHECK(r.status().is_ok());
  std::string moved = std::move(r).value();
  CHECK_EQ(moved, std::string("hello"));
  CHECK(Status::ok().is_ok());
  CHECK(Status().code() == Code::Ok);
}

EPIGRAM_TEST(result_error_holds_status) {
  Result<int> r(Status(Code::NotFound, "missing"));
  CHECK(!r.is_ok());
  CHECK(r.status().code() == Code::NotFound);
  CHECK_EQ(r.status().message(), std::string("missing"));
}

EPIGRAM_TEST(code_names_cover_all_codes) {
  CHECK_EQ(std::string(epigram::code_name(Code::Ok)), std::string("Ok"));
  CHECK_EQ(std::string(epigram::code_name(Code::Invalid)), std::string("Invalid"));
  CHECK_EQ(std::string(epigram::code_name(Code::NoMem)), std::string("NoMem"));
  CHECK_EQ(std::string(epigram::code_name(Code::Full)), std::string("Full"));
  CHECK_EQ(std::string(epigram::code_name(Code::Empty)), std::string("Empty"));
  CHECK_EQ(std::string(epigram::code_name(Code::Cancelled)), std::string("Cancelled"));
  CHECK_EQ(std::string(epigram::code_name(Code::Corrupt)), std::string("Corrupt"));
  CHECK_EQ(std::string(epigram::code_name(Code::Io)), std::string("Io"));
  CHECK_EQ(std::string(epigram::code_name(Code::NotFound)), std::string("NotFound"));
  CHECK_EQ(std::string(epigram::code_name(Code::Backend)), std::string("Backend"));
  CHECK_EQ(static_cast<int>(Code::Backend), -9);
  CHECK_EQ(std::string(epigram::code_name(static_cast<Code>(-99))), std::string("Unknown"));
}
