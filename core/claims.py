"""
core/claims.py — every security claim the Security page makes, and the tests
that back it.

A claim that is not backed by a test does not go on the page. Each entry
names the test(s) that would fail if the claim stopped being true;
tests/test_security_claims.py checks that every named test exists and that
the page renders exactly these claims.

Wording rule: say what the code does and where it stops. "This process
refuses X" is testable; "nothing can ever leave the machine" is not.
"""

from __future__ import annotations

SECURITY_CLAIMS: list[dict] = [
    {
        "text": "Sign-in is required; new accounts stay pending until an "
                "administrator approves them.",
        "evidence": [
            "tests/test_accounts.py::test_app_first_run_admin_can_sign_in",
            "tests/test_audit_coverage.py::"
            "test_failed_login_is_audited_without_password",
        ],
    },
    {
        "text": "Roles are enforced where each action runs, not by hiding "
                "buttons: employees ask and read; operators can also run "
                "code and generate files through the approval gate; "
                "administrators can also manage users, the corpus, Global "
                "mode and the audit export. Every refusal is audited.",
        "evidence": [
            "tests/test_rbac.py::test_every_role_against_every_permission",
            "tests/test_rbac.py::"
            "test_employee_code_request_is_denied_before_the_gate",
            "tests/test_security_claims.py::"
            "test_admin_panel_is_admin_only",
            "tests/test_global_mode.py::test_only_admin_can_toggle",
        ],
    },
    {
        "text": "Cached answers and generated files are private to the user "
                "(and chat) that produced them; an administrator can see "
                "other users' only on the Admin page, and every such view is "
                "audited.",
        "evidence": [
            "tests/test_isolation.py::"
            "test_user_b_never_gets_user_a_cached_answer_in_the_app",
            "tests/test_isolation.py::"
            "test_user_b_never_sees_user_a_files_in_the_app",
            "tests/test_isolation.py::"
            "test_admin_view_of_other_users_outputs_is_audited",
        ],
    },
    {
        "text": "Hash-chained audit trail of sign-ins (including failures), "
                "questions, tool calls, approvals by name, uploads, fetches "
                "and blocked connections; editing any record is detected at "
                "that record.",
        "evidence": [
            "tests/test_audit_coverage.py::"
            "test_app_audits_failed_login_login_and_logout",
            "tests/test_audit_coverage.py::test_approval_records_username",
            "tests/test_audit_chain.py::"
            "test_tamper_drill_detects_edit_at_exact_record",
            "tests/test_audit_chain.py::test_chain_survives_large_records",
        ],
    },
    {
        "text": "Models are only called through a loopback Ollama; a "
                "non-loopback model host makes the app refuse to start.",
        "evidence": [
            "tests/test_security_claims.py::"
            "test_non_loopback_ollama_host_is_refused",
        ],
    },
    {
        "text": "This process refuses every non-loopback connection, datagram "
                "and DNS lookup made through Python's socket module; the "
                "guard is installed before Streamlit starts, and every "
                "refusal is counted and audited.",
        "evidence": [
            "tests/test_egress.py::"
            "test_every_blocked_attempt_is_counted_and_audited",
            "tests/test_launcher.py::"
            "test_check_passes_with_guard_installed_before_streamlit",
            "tests/test_launcher.py::test_launched_server_never_reaches_out",
        ],
    },
    {
        "text": "The web server listens on 127.0.0.1 only, with CORS and XSRF "
                "protection on and usage statistics off.",
        "evidence": [
            "tests/test_launcher.py::test_launched_server_never_reaches_out",
            "tests/test_launcher.py::test_repo_streamlit_config_is_safe",
        ],
    },
    {
        "text": "Global mode - the only feature that goes online - is off by "
                "default, administrator-only, shown by a red banner while "
                "on, and every fetch or refusal is audited.",
        "evidence": [
            "tests/test_global_mode.py::test_off_by_default",
            "tests/test_global_mode.py::"
            "test_non_admin_refused_even_when_on",
            "tests/test_global_mode.py::"
            "test_banner_only_when_on_and_toggle_is_admin_only",
        ],
    },
    {
        "text": "Global-mode fetches run in a separate process that follows "
                "no redirects by itself and checks every hop and every "
                "resolved address: loopback, private, link-local and cloud "
                "metadata addresses are refused.",
        "evidence": [
            "tests/test_global_mode.py::"
            "test_redirect_to_internal_address_is_not_followed",
            "tests/test_global_mode.py::test_non_public_addresses_blocked",
            "tests/test_global_mode.py::"
            "test_dns_rebinding_between_check_and_connect_is_refused",
        ],
    },
    {
        "text": "Global-mode answers see only the fetched public text, never "
                "the private document index.",
        "evidence": [
            "tests/test_security_claims.py::"
            "test_global_answer_never_sees_private_corpus",
        ],
    },
    {
        "text": "Every citation in an answer is checked against the passages "
                "actually retrieved; one that matches nothing is marked "
                "'unverified' in place.",
        "evidence": [
            "tests/test_security_claims.py::"
            "test_fabricated_citation_is_flagged",
        ],
    },
    {
        "text": "Running code and writing files pause for a named person's "
                "approval; nothing runs before the click.",
        "evidence": [
            "tests/test_security_claims.py::"
            "test_gated_tool_does_not_run_before_approval",
            "tests/test_audit_coverage.py::test_approval_records_username",
        ],
    },
    {
        "text": "Model-written code runs in a separate, memory-capped process "
                "confined to its own workspace, with no sockets and no "
                "subprocesses.",
        "evidence": [
            "tests/test_sandbox.py::test_pandas_cannot_read_system_file",
            "tests/test_sandbox.py::"
            "test_openpyxl_cannot_write_outside_workspace",
            "tests/test_sandbox.py::test_socket_via_library_import_is_blocked",
            "tests/test_sandbox.py::test_memory_cap",
        ],
    },
    {
        "text": "Drawing changes are found by deterministic comparison; "
                "unrelated drawings are refused.",
        "evidence": [
            "tests/test_revdiff.py::test_detects_every_ground_truth_change",
            "tests/test_revdiff.py::"
            "test_refuses_unrelated_drawing_on_same_template",
            "tests/test_revdiff.py::test_refuses_different_drawing_numbers",
            "tests/test_revdiff.py::test_refuses_a_different_sheet_entirely",
            "tests/test_drawings.py::"
            "test_drawing_requests_go_to_the_tools_not_a_vision_model",
        ],
    },
    {
        "text": "Each question is routed to an installed model that can do "
                "that kind of task and fits free memory; a model that cannot "
                "do the task is never chosen, and every routing decision is "
                "audited with its reason and the memory headroom.",
        "evidence": [
            "tests/test_router.py::"
            "test_never_picks_a_model_that_cannot_do_the_task",
            "tests/test_router.py::test_picks_model_that_fits_free_memory",
            "tests/test_router.py::"
            "test_decision_is_audited_with_candidates_and_headroom",
        ],
    },
    {
        "text": "The status badges are checked live: the model must be "
                "installed and answering, the guard installed, and every "
                "code/file tool gated.",
        "evidence": [
            "tests/test_status_badges.py::"
            "test_model_amber_when_ollama_up_but_model_missing",
            "tests/test_status_badges.py::"
            "test_airgap_badge_follows_the_real_socket_patch",
            "tests/test_status_badges.py::"
            "test_approval_badge_red_if_a_side_effect_tool_is_ungated",
        ],
    },
]

# Limits said on the page, not hidden.
LIMITS: list[str] = [
    "The network guard covers this Python process. Ollama, the Global-mode "
    "fetcher and the code sandbox are separate processes with their own "
    "controls; a host firewall rule is the machine-wide guarantee.",
    "Deleting the audit log outright is not detectable from the log itself.",
    "Roles and per-user privacy are enforced by this app. Anyone with "
    "operating-system access to the data folder can read its files "
    "directly; protect it with OS permissions or disk encryption.",
]
