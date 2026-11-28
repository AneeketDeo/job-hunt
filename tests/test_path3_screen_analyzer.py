"""
Unit & Browser Integration Tests for Path 3 Screen Analysis, ScreeningQuestionAgent, and Dashboard Review Queues
Validates:
1. ProfileRepository fixes from screenshot audit (Current Employer Name, Experience in Months, Blood Relatives, Hybrid Work)
2. ScreeningQuestionAgent candidate goals context, PII incapable guards, and LLM review tracking
3. PendingQuestionsManager dual queues (flagged incapable vs AI-inferred review) & multi-question per-job keys
4. Live Playwright Greenhouse React-Select combobox & red validation-error detection test
5. FastAPI /api/naukri/pending-questions & /api/naukri/review-ai-answer endpoints
"""
import asyncio
import inspect
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi.testclient import TestClient
from config.settings import settings
from src.api.main import app
from src.core.profile_repository import ProfileRepository
from src.agents.screening_responder.question_agent import ScreeningQuestionAgent
from src.automation.ats_engine import AdaptiveExternalApplyEngine
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.automation.pending_questions_manager import PendingQuestionsManager
from src.automation.browser_factory import safe_playwright_exec


def test_profile_hr_screening_fields():
    """Verify ProfileRepository fixes every field shown in the NICE Greenhouse screenshot."""
    print("\n--- Test 1: ProfileRepository Screenshot Audit Fixes ---")
    repo = ProfileRepository()

    # Fixed bug: 'Current Employer Name' previously matched 'current_ctc' -> '8.6 LPA'
    emp_name = repo.get_answer_details("Current Employer Name*")
    assert emp_name["is_known"] is True
    assert "Enterprise AI Solutions" in emp_name["answer"], f"Got: {emp_name}"
    print(f"  ✅ 'Current Employer Name*' -> '{emp_name['answer']}' (no longer '8.6 LPA')")

    # Fixed bug: 'Total relevant experience (in Months)' previously returned '3' instead of '36'
    exp_months = repo.get_answer_details("Total relevant experience (in Months)*")
    assert exp_months["is_known"] is True
    assert exp_months["answer"] == "36", f"Got: {exp_months}"
    print(f"  ✅ 'Total relevant experience (in Months)*' -> '{exp_months['answer']}'")

    # Notice period in days
    np_days = repo.get_answer_details("Notice Period (days)*")
    assert np_days["is_known"] is True
    assert np_days["answer"] == "30", f"Got: {np_days}"
    print(f"  ✅ 'Notice Period (days)*' -> '{np_days['answer']}'")

    # Relatives vs Degree distinction
    rel_res = repo.get_answer_details(
        "Do you have any first degree/blood relatives working at NICE?*",
        choices=["Yes", "No"],
    )
    assert rel_res["is_known"] is True
    assert rel_res["answer"] == "No", f"Got: {rel_res}"
    print(f"  ✅ 'Blood relatives at NICE?' -> '{rel_res['answer']}' (not degree!)")

    # Holding other offers
    offers_res = repo.get_answer_details("Do you hold any other offers?*", choices=["Yes", "No"])
    assert offers_res["is_known"] is True
    assert offers_res["answer"] == "Yes", f"Got: {offers_res}"
    print(f"  ✅ 'Do you hold any other offers?*' -> '{offers_res['answer']}'")

    # Open to hybrid
    hybrid_res = repo.get_answer_details(
        "Open to hybrid mode of work? (2 days office, 3 days WFH)*",
        choices=["Yes", "No"],
    )
    assert hybrid_res["is_known"] is True
    assert hybrid_res["answer"] == "Yes", f"Got: {hybrid_res}"
    print(f"  ✅ 'Open to hybrid mode of work?' -> '{hybrid_res['answer']}'")

    # Country & Location
    country_res = repo.get_answer_details("Country")
    assert country_res["is_known"] is True and country_res["answer"] == "India"
    print("  ✅ 'Country' -> 'India'")


async def _run_agent_checks():
    agent = ScreeningQuestionAgent()
    ctx = agent.build_candidate_goals_context(is_dubai=False)
    assert "Pune, India" in ctx and "Dubai, UAE" in ctx and "18.5" in ctx
    print("  ✅ Candidate career goals & targets loaded into ScreeningQuestionAgent context")

    # PII sensitive prompt must ALWAYS return incapable=False
    pii_res = await agent.answer_question("Enter your PAN Card Number*", field_type="text")
    assert pii_res["capable"] is False
    assert pii_res["source"] == "incapable"
    assert pii_res["needs_human_review"] is True
    print("  ✅ Sensitive PII prompt ('PAN Card Number') cleanly marked incapable & flagged")

    # Known rule fast-path
    rule_res = await agent.answer_question("Do you hold any other offers?*", choices=["Yes", "No"], field_type="combobox")
    assert rule_res["capable"] is True and rule_res["answer"] == "Yes"
    print("  ✅ ScreeningQuestionAgent resolved 'Do you hold any other offers?' -> 'Yes'")


def test_screening_question_agent():
    """Verify ScreeningQuestionAgent goals context & incapable guards."""
    print("\n--- Test 2: ScreeningQuestionAgent Context & Capability Guards ---")
    asyncio.run(_run_agent_checks())


def test_pending_questions_dual_queues_and_api():
    """Verify PendingQuestionsManager handles flagged vs AI-review queues & API routes cleanly."""
    print("\n--- Test 3: PendingQuestionsManager Dual Queues & FastAPI Endpoints ---")
    mgr = PendingQuestionsManager()
    orig_data = mgr.load_pending()

    try:
        # Clean test job entries
        test_job_id = "test_job_nice_999"
        mgr.add_pending_question(
            job_id=test_job_id,
            title="Software Engineer, CX",
            company="NICE",
            url="https://www.naukri.com/job-listings-nice-test",
            location="Pune, India",
            question="Do you hold an active Employee Referral ID?",
            choices=["Yes", "No"],
            platform="naukri",
            reasoning="Referral ID not present in candidate profile.",
        )
        mgr.add_ai_review_question(
            job_id=test_job_id,
            title="Software Engineer, CX",
            company="NICE",
            url="https://www.naukri.com/job-listings-nice-test",
            location="Pune, India",
            question="Relevant Skill related to the Job?",
            ai_answer="Python, FastAPI, Redis, Elasticsearch, Docker, GenAI Agents",
            reasoning="Aligned candidate core stack with JD requirements.",
            confidence=0.91,
            platform="naukri",
        )

        flagged = mgr.get_flagged_questions()
        reviews = mgr.get_ai_review_questions()
        assert any(q["job_id"] == test_job_id and q["status"] == "pending_candidate_answer" for q in flagged)
        assert any(r["job_id"] == test_job_id and r["status"] == "ai_inferred_review" for r in reviews)
        print("  ✅ Same job_id cleanly maintains distinct flagged & AI-review entries without overwriting")

        client = TestClient(app)
        resp = client.get("/api/naukri/pending-questions")
        assert resp.status_code == 200
        payload = resp.json()
        assert "questions" in payload and "ai_reviews" in payload
        assert payload["pending_count"] >= 1 and payload["review_count"] >= 1
        print(f"  ✅ GET /api/naukri/pending-questions returned pending_count={payload['pending_count']}, review_count={payload['review_count']}")

        # Review AI item (dismiss so qa_bank stays clean)
        review_eid = next(r["entry_id"] for r in reviews if r["job_id"] == test_job_id)
        rev_resp = client.post("/api/naukri/review-ai-answer", json={"entry_id": review_eid, "action": "dismiss"})
        assert rev_resp.status_code == 200
        assert rev_resp.json()["status"] == "success"
        print("  ✅ POST /api/naukri/review-ai-answer processed review action cleanly")
    finally:
        # Restore user's live pending_questions.json
        mgr.save_pending(orig_data)


async def _run_live_greenhouse_dom_test():
    from playwright.async_api import async_playwright

    mock_html = """
    <!DOCTYPE html>
    <html>
    <head><title>Software Engineer, CX - Powered by Greenhouse</title></head>
    <body>
      <form id="application_form">
        <div class="field"><label for="first_name">First Name*</label><input id="first_name" type="text" /></div>
        <div class="field"><label for="last_name">Last Name*</label><input id="last_name" type="text" /></div>
        <div class="field"><label for="email">Email*</label><input id="email" type="email" /></div>
        <div class="field"><label for="resume">Resume/CV*</label><input id="resume" type="file" /></div>

        <!-- React-Select Combobox 1: Blood Relatives -->
        <div class="field" id="rel_container">
          <label for="q_rel">Do you have any first degree/blood relatives working at NICE?*</label>
          <div class="select__control" id="ctrl_rel">
            <span class="select__placeholder" id="val_rel">Select...</span>
            <input role="combobox" id="q_rel" aria-expanded="false" />
          </div>
          <div id="menu_rel" role="listbox" style="display:none;">
            <div id="rel-option-0" class="select__option" role="option" onclick="selectOpt('val_rel','menu_rel','err_rel','Yes')">Yes</div>
            <div id="rel-option-1" class="select__option" role="option" onclick="selectOpt('val_rel','menu_rel','err_rel','No')">No</div>
          </div>
          <div class="field-error" id="err_rel">This field is required.</div>
        </div>

        <!-- Text: Current Employer Name -->
        <div class="field">
          <label for="q_emp">Current Employer Name*</label>
          <input id="q_emp" type="text" />
        </div>

        <!-- Text: Experience in Months -->
        <div class="field">
          <label for="q_months">Total relevant experience (in Months)*</label>
          <input id="q_months" type="text" />
        </div>

        <!-- React-Select Combobox 2: Other offers -->
        <div class="field" id="off_container">
          <label for="q_offers">Do you hold any other offers?*</label>
          <div class="select__control" id="ctrl_off">
            <span class="select__placeholder" id="val_off">Select...</span>
            <input role="combobox" id="q_offers" aria-expanded="false" />
          </div>
          <div id="menu_off" role="listbox" style="display:none;">
            <div id="off-option-0" class="select__option" role="option" onclick="selectOpt('val_off','menu_off','err_off','Yes')">Yes</div>
            <div id="off-option-1" class="select__option" role="option" onclick="selectOpt('val_off','menu_off','err_off','No')">No</div>
          </div>
          <div class="field-error" id="err_off">This field is required.</div>
        </div>

        <!-- Incapable / Sensitive PII Required Field -->
        <div class="field">
          <label for="q_pan">PAN Card Number*</label>
          <input id="q_pan" type="text" aria-invalid="true" />
          <div class="field-error" id="err_pan">This field is required.</div>
        </div>

        <button id="submit_app" type="button">Submit application</button>
      </form>
      <script>
        function wireMenu(ctrlId, menuId) {
          document.getElementById(ctrlId).addEventListener('click', () => {
            document.querySelectorAll('[role="listbox"]').forEach(m => m.style.display = 'none');
            document.getElementById(menuId).style.display = 'block';
          });
        }
        wireMenu('ctrl_rel', 'menu_rel');
        wireMenu('ctrl_off', 'menu_off');
        function selectOpt(valId, menuId, errId, txt) {
          const v = document.getElementById(valId);
          v.innerText = txt;
          v.className = 'select__singleValue';
          document.getElementById(menuId).style.display = 'none';
          document.getElementById(errId).style.display = 'none';
        }
      </script>
    </body>
    </html>
    """

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.set_content(mock_html)

        candidate = ProfileRepository().load()
        pdf_path = ProfileRepository.get_persistent_resume_path() or (PROJECT_ROOT / "data" / "resumes" / "candidate_resume.pdf")
        if not pdf_path.exists():
            pdf_path.parent.mkdir(parents=True, exist_ok=True)
            pdf_path.write_bytes(b"%PDF-1.4\n%Mock Resume\n")

        engine = AdaptiveExternalApplyEngine(page, candidate)
        rep = await engine.apply_adaptively(
            pdf_path=pdf_path,
            is_dubai=False,
            dry_run=True,
            job_info={"job_id": "nice_mock_1", "title": "Software Engineer, CX", "company": "NICE"},
        )

        val_rel = await page.inner_text("#val_rel")
        val_off = await page.inner_text("#val_off")
        val_emp = await page.input_value("#q_emp")
        val_months = await page.input_value("#q_months")

        await browser.close()

        assert val_rel == "No", f"Expected 'No' for blood relatives React-Select, got '{val_rel}'"
        assert val_off == "Yes", f"Expected 'Yes' for other offers React-Select, got '{val_off}'"
        assert val_emp == "Enterprise AI Solutions", f"Expected 'Enterprise AI Solutions', got '{val_emp}'"
        assert val_months == "36", f"Expected '36' months, got '{val_months}'"

        # ONLY PAN Card Number should be flagged in unknown_questions (not resolved React-Selects!)
        assert rep["status"] == "needs_user_answer", f"Expected needs_user_answer due to flagged PAN field, got {rep['status']}"
        flagged_prompts = [u["prompt"].lower() for u in rep["unknown_questions"]]
        assert any("pan" in fp for fp in flagged_prompts), f"Expected PAN Card Number flagged, got {flagged_prompts}"
        assert len(flagged_prompts) == 1, f"Expected ONLY 1 flagged field, got {flagged_prompts}"

        print("  ✅ Live Browser DOM: React-Select 'Blood Relatives' selected -> 'No'")
        print("  ✅ Live Browser DOM: React-Select 'Other Offers' selected -> 'Yes'")
        print("  ✅ Live Browser DOM: 'Current Employer Name' -> 'Enterprise AI Solutions'")
        print("  ✅ Live Browser DOM: 'Experience (in Months)' -> '36'")
        print("  ✅ Live Browser DOM: Validation error & incapable PII field flagged -> status='needs_user_answer'")


def test_live_greenhouse_dom():
    """Verify AdaptiveExternalApplyEngine handles real React-Select DOM and red validation warnings."""
    print("\n--- Test 4: Live Playwright Greenhouse React-Select & Validation Error Test ---")
    asyncio.run(safe_playwright_exec(_run_live_greenhouse_dom_test))


def test_naukri_and_ats_methods():
    """Verify expected engine methods & strict exclusions."""
    print("\n--- Test 5: Engine Method Contracts ---")
    src_submit = inspect.getsource(AdaptiveExternalApplyEngine._find_submit_button)
    has_bad_submit = "button:has-text('Apply Now')" in src_submit or 'button:has-text("Apply Now")' in src_submit
    assert not has_bad_submit
    assert hasattr(AdaptiveExternalApplyEngine, "_handle_custom_dropdowns")
    assert hasattr(AdaptiveExternalApplyEngine, "_scan_screen_validation_errors")
    assert hasattr(NaukriAutoApplyEngine, "_resolve_external_page")
    assert hasattr(NaukriAutoApplyEngine, "_handle_naukri_resume_update_prompt")
    assert hasattr(NaukriAutoApplyEngine, "_wait_for_naukri_jd_hydration")

    src_apply = inspect.getsource(NaukriAutoApplyEngine.apply_to_job)
    assert "Apply button clicked and application recorded." not in src_apply, "Must never blindly mark applied in live mode without confirmation!"
    assert "_wait_for_naukri_jd_hydration" in src_apply

    src_locate = inspect.getsource(NaukriAutoApplyEngine._locate_apply_button)
    assert "closest('header, nav, footer')" in src_locate

    html = (PROJECT_ROOT / "src" / "api" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "ai-review-questions-list" in html
    assert "handleAiReviewAction" in html
    print("  ✅ All engine contracts, SPA hydration & unconfirmed-apply guard verified")


if __name__ == "__main__":
    test_profile_hr_screening_fields()
    test_screening_question_agent()
    test_pending_questions_dual_queues_and_api()
    test_live_greenhouse_dom()
    test_naukri_and_ats_methods()
    print("\n🎉 ALL PATH 3, SCREENING AGENT & VALIDATION TESTS PASSED SUCCESSFULLY!\n")
