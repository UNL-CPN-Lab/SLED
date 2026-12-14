# Reference hashes of the slot-owner function

`slice_tdm_test.cpp` compares the production slot-owner function (`lib/scheduler/slicing/slice_tdm.cpp`) with 140 FNV-1a
hashes of the owner sequences of the reference implementation. To regenerate or audit the table, run
`OAI_TREE=<reference source tree> ./run_owner_hashes.sh` (add `--check` to compare it with the test): the script cuts the
reference functions out of the source tree verbatim, compiles them with `owner_hashes_main.c` and prints the table lines.
The patterns and weight sets of `owner_hashes_main.c` must stay in step with `make_pattern_cases()` and `weight_sets()` in the test.
