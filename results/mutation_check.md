# Mutation check: can this suite fail?

Each row removes exactly one guarantee the design claims, runs the whole suite, and
records which test caught it. A suite of passing tests is not evidence unless it can
fail. Regenerate with `python scripts/mutation_check.py`.

**22/22 mutants caught.**

The `expected` column names the test that *should* catch each mutation, so a mutant
caught only by some unrelated test is reported as a weaker result rather than counted
as a clean pass — "something went red" is not the same as "the guarantee is covered".

| # | guarantee removed | caught | by |
|---|---|---|---|
| 1 | HLC.observe stops folding in the remote timestamp, so causality is lost | **yes** | `test_a_resolution_outranks_a_candidate_from_a_fast_clock`, `test_lww_correction_beats_a_fast_clock`, `test_no_correction_is_ever_reverted`, `test_observe_is_monotonic_across_many_remotes` |
| 2 | HLC.encode uses a narrower physical field, so string order stops matching tuple order | **yes** | `test_encoded_order_matches_tuple_order`, `test_hlc_encoding_matches` |
| 3 | op ids stop covering the value, so two different edits collide as one op | **yes** | `test_an_op_with_a_forged_id_is_refused`, `test_op_ids_match_between_python_and_the_pwa`, `test_two_edits_differing_only_in_value_are_distinct_ops` |
| 4 | canonical JSON stops sorting keys, so one GPS reading hashes two ways | **yes** | `test_canonical_json_matches`, `test_no_op_is_ever_lost`, `test_op_ids_match_between_python_and_the_pwa` |
| 5 | the server rejects an op it cannot interpret instead of deferring it | **yes** | `test_a_future_schema_op_is_a_200_and_deferred`, `test_an_op_is_durable_before_it_is_interpreted`, `test_an_out_of_range_severity_is_left_alone_not_guessed`, `test_reproject_recovers_deferred_ops_after_the_field_is_added` |
| 6 | projection folds raw ops, so a legacy severity=3 reads as moderate not critical | **yes** | `test_a_v1_device_captures_using_its_own_field_names`, `test_a_v1_device_reads_its_own_severity_on_its_own_scale`, `test_migration_preserves_op_identity`, `test_the_log_is_verbatim_but_the_projection_is_migrated` |
| 7 | the v2->v3 severity migration becomes the identity, downgrading critical defects | **yes** | `test_a_v1_device_reads_its_own_severity_on_its_own_scale`, `test_a_v1_severity_migrates_through_both_hops`, `test_migration_preserves_op_identity`, `test_severity_rescale_is_not_the_identity` |
| 8 | max_wins takes the max over ALL ops, so a grade can never be corrected downward | **yes** | `test_max_wins_honours_a_sequential_downgrade`, `test_no_correction_is_ever_reverted` |
| 9 | OR-Set removal keys on values, so a concurrent re-add of a tag is cancelled | **yes** | `test_or_set_concurrent_readd_survives_a_removal` |
| 10 | manual_review resolves silently by clock instead of flagging a disagreement | **yes** | `test_a_resolution_outranks_a_candidate_from_a_fast_clock`, `test_a_resolution_reaches_the_devices`, `test_a_resolution_reopens_when_a_new_candidate_arrives`, `test_concurrent_verdicts_are_held_not_resolved` |
| 11 | an unknown GPS accuracy sorts as 0, so a legacy fix beats every measured one | **yes** | `test_unknown_gps_accuracy_is_treated_as_worst_case` |
| 12 | notes dedupe on text, so two inspectors writing the same words lose one entry | **yes** | `test_append_keeps_every_note_including_identical_text`, `test_no_content_loss_on_accumulating_fields` |
| 13 | the device clears its whole outbox on any response, losing unacked edits | **yes** | `test_ack_only_clears_the_ids_the_server_named`, `test_sync_until_drained_reports_progress` |
| 14 | an old client deletes ops naming fields it does not know — the app-update disaster | **yes** | `test_an_old_client_shows_a_partial_record_but_keeps_every_op`, `test_an_old_client_still_forwards_ops_it_cannot_read` |
| 15 | an upload resumes from the client's own index instead of the server's bitmap | **yes** | `test_an_upload_survives_an_interruption_over_http` |
| 16 | a short chunk is accepted, so an interrupted upload yields a right-length hole | **yes** | `test_a_wrong_length_chunk_is_refused_by_index` |
| 17 | an upload completes without verifying the whole-file digest | **yes** | `test_finalise_refuses_a_whole_file_digest_mismatch` |
| 18 | `more` counts the whole log, so a device asks for pages it will never be sent | **yes** | `test_more_is_computed_under_the_device_filter` |
| 19 | the cursor does not advance past a device's own ops, so every pull rescans them | **yes** | `test_the_cursor_advances_past_the_devices_own_ops` |
| 20 | a resolution cites only the op it chose, so it re-raises the conflict it settled | **yes** | `test_a_resolution_outranks_a_candidate_from_a_fast_clock`, `test_a_resolution_reaches_the_devices`, `test_a_resolution_reopens_when_a_new_candidate_arrives`, `test_conflicts_are_served_and_resolvable` |
| 21 | a resolution's timestamp does not fold in the candidates, so it may sort before them | **yes** | `test_a_resolution_outranks_a_candidate_from_a_fast_clock` |
| 22 | every field cites deps, so append payloads grow quadratically | **yes** | `test_deps_are_not_cited_on_accumulating_fields`, `test_the_pwa_declares_the_same_deps_policies` |

## Two ways this check could lie to itself

1. **A mutation that does not apply.** If the search string no longer matches, the
   file is unchanged, the suite passes, and the row is indistinguishable from a real
   coverage gap. Every mutation therefore asserts it changed the file, and a no-op is
   an `ERROR` row that fails the check.
2. **Stale bytecode.** A mutation that edits a line without changing its byte length
   can let Python reuse a cached `.pyc` after the file is restored — so a later mutant
   silently tests the pre-mutation source. `__pycache__` is purged before every run
   *and* `PYTHONDONTWRITEBYTECODE` is set.

The suite is also required to be **green before any mutation is applied**. Mutation
results measured from a red baseline are meaningless, and "everything failed" would
otherwise read as "every mutant caught".
