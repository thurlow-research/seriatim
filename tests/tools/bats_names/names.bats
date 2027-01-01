#!/usr/bin/env bats
# Which bats test names declare a TD ID (tools/ci/bats_td.py). CI runs this on a real bats and
# expects it to fail: the report must mark ZZ4 failed and ZZ5 skipped. Never uploaded.

@test "[ZZ1] a passing test declares its ID" {
    true
}

@test "[ZZ2] [ZZ3] two IDs, with <xml> & \"quotes\"" {
    true
}

@test "[ZZ4] a failing test discharges nothing" {
    false
}

@test "[ZZ5] a skipped test discharges nothing" {
    skip "on purpose"
}

@test "a name that only mentions [ZZ6] declares nothing" {
    true
}
