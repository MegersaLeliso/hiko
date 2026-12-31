#!/usr/bin/env bash
# Usage: ./run.sh [run|live] | dashboard | login | mail-login | scout | dry-run | test     (no argument = live run)
set -euo pipefail
cd "$(dirname "$0")"
PY=.venv/bin/python
case "${1:-run}" in
  dashboard) $PY dashboard.py ;;
  login)     $PY browser.py --login ;;
  mail-login) $PY email_tracker.py --login ;;   # re-sign the email-check profile in to Gmail (visible window)
  scout)     $PY scraper.py ;;
  dry-run)   $PY pipeline.py --dry-run ;;
  run|live)  $PY pipeline.py --live ;;
  test)      export HIKO_AI_ANSWERS_PROVIDER=mock   # tests never call an AI API (Gemini or Claude)
             $PY tests/test_filter.py && $PY tests/test_tailor.py && $PY tests/test_simplify.py && $PY tests/test_underclassmen_source.py && $PY tests/test_dashboard_source.py && $PY tests/test_sms_phone.py && $PY tests/test_form_prefs.py && $PY tests/test_digest.py && $PY tests/test_mail_check.py && $PY tests/test_email_matching.py && $PY tests/test_needs_me_fixes.py && $PY tests/test_invite_reviews.py && $PY tests/test_invite_ignores.py && $PY tests/test_dashboard_tabs.py && $PY tests/test_shelf_source.py && $PY tests/test_ai_answers.py && $PY tests/test_blocker_triage.py && $PY tests/test_self_mail_links.py && $PY tests/test_portal_widgets.py && $PY tests/test_work_auth_guard.py && $PY tests/test_needs_me_recovery.py && $PY tests/test_visa_queue.py && $PY tests/test_visa_reuse.py && $PY tests/test_question_queue.py && $PY tests/test_handoff.py && $PY tests/test_needs_me_queues.py && $PY tests/test_exclusions.py ;;
  *) echo "unknown command"; exit 1 ;;
esac
