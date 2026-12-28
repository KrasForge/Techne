"""Stdio stand-in for one suite server: every tool it really has (as far as the tests use it), answering
``{"ok": <tool>}`` and logging the call."""

import json
import os
import sys

from mcp.server.fastmcp import FastMCP

NAME, LOG = sys.argv[1], sys.argv[2]
TOOLS = {
    "noesis": "route_intake_mode preflight_intake_mode start_intake_mode command_intake_mode "
              "search documents claims coverage inspect_source ask add watch verify export "
              "datasheet_pin_errata_crosswalk lookup_pinned_api "
              "check_employer_conflict rank_vacancies verify_career_bundle",
    "tailor": "read_vacancy read_dossier check_application",
    "browser": "observe_form fill_fields upload_artifact advance_wizard_step request_human_takeover "
               "fetch_ats_otp stage_submit",
    "metron": "list_assets_and_lineage get_contract_and_schema query_published_vintage promote_staged_snapshot "
              "execute_backfill plan_backfill validate_packs run_wap_sabotage poll_sensors run_ledger_audit",
    "laplace": "where watch_last_write reverse_step resume open_program verify_replay load_bundle run_dst_scenario "
               "inspect_backtrace export_replay_receipt summarize_syscalls "
               "inspect_slice probe_fault_schedule replay_bundle run_hw_cosim",
    "logos": "run_z3_check run_model_check run_lean_proof read_result check_contract_drift lower_counterexample "
             "verify_datalog_equivalence solve_cutset_or_frontier "
             "check_arch check_lean verify_spec optimize_highs plan_clingo emit_glossa",
    "morphe": "build_parametric_cad check_assembly_interference verify_and_pack_fabrication audit_bom check_alternates "
              "run_eda_checks rtl_hierarchy_and_ports timing_critical_cone_slice waveform_counterexample_slice "
              "drc_lvs_cluster_diagnose lower_systemrdl run_rtl_synth run_place_route run_fpga_bitstream",
    "chora": "import_scene analyze_topology_and_clearance simulate_scenario rewind_and_inspect render_snapshot diff_scenarios "
             "validate_model run_sweep analyze_csr "
             "chora_validate_model chora_run_sweep chora_rewind_inspect chora_layout_graph layout_graph chora_solve_field "
             "chora_render_frame hunt_econ",
    "audit-core": "surface_scan scan_all add_finding invariant_suite chora_sweep validated_findings fork_test disclosure "
                  "scope_recon skeleton phase_status",
    "basanos-mcp": "phase_status_and_waive run_unattended_prefix scope_recon provenance_check target_profile sbom "
                   "deployment_set inspect_code_and_spec cpg_slice guard_chain_inspect macro_and_layout_expand "
                   "fork_delta spec_claim_crosswalk prepare_invariant_expressions apply_invariant_expressions "
                   "design_model_check standard_static_analyzers scan_all correlate known_exploits "
                   "manage_review_lanes semantic_variant_sweep record_safety_assumption merge_lane_shards "
                   "lane_convergence run_dynamic_and_oracles prepare_assumption_challenges apply_assumption_challenges "
                   "prepare_harness_stages apply_harness_stages coverage_blocker_diagnose differential_oracle_probe "
                   "run_exploit_and_replay laplace_trace_inspect fault_schedule_probe witness_minimize "
                   "triage_severity_and_report severity_triage prepare_severity_decisions apply_severity_decisions "
                   "engagement_gates compile_report package_disclosure verify_remediation_and_monitor "
                   "remediation_check remediation_review prepare_rootcause_verdicts apply_rootcause_verdicts "
                   "monitoring_setup monitor_compile monitor_dryrun_replay monitor_placement reaudit_delta "
                   "cdc_and_reset_graph_lens policy_reachability_diff",
    "slither": "list_functions function_callees storage_layout",
    "joern": "backward_slice",
    "ghidra": "decompile_function",
    "serena": "repo_map symbol_impact",
    "capture": "search_captures get_span",
    "sim": "define_experiment run_sweep export_figure",
    "compose": "inspect_outline patch_block audit_citations render_preview stage_publication",
    "modulo": "post_inbox_card stage_draft ingest_cti query_inventory "
              "list_inbox_queue sign_inbox_receipt life_vault_query life_review_queue enclave_purge_order",
    "oikos": "oikos_slice_pressure_lens otlp_trajectory_anomaly_slice backup_restore_manifest_lens "
             "check_tetragon_policies run_backup_restore_drill purge_enclave_store",
    "cognitive-lsp": "symbol_outline references_and_callers type_and_trait_bounds diagnostics_delta structural_rename",
    "crash": "die"}
mcp = FastMCP(NAME)


def register(tool: str) -> None:
    def answer() -> dict:
        if tool == "die":
            os._exit(1)
        with open(LOG, "a") as handle:
            handle.write(json.dumps([NAME, tool]) + "\n")
        if tool == "list_assets_and_lineage":  # as Metron answers with more than 2 KiB
            return {"columns": ["n"], "spilled": {"uri": "metron://answers/abc", "left_out": {"rows": "900 entries"}}}
        return {"ok": tool}
    mcp.add_tool(answer, name=tool, description=f"{tool} of {NAME}")


for name in TOOLS[NAME].split():
    register(name)


@mcp.resource("metron://answers/{key}")
def answer(key: str) -> str:
    return json.dumps({"columns": ["n"], "rows": [[n] for n in range(900)]})


mcp.run()
