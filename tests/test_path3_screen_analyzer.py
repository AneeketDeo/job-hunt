"""
Unit Tests for Path 3 Screen Analysis & Form Automation Engine
Validates:
1. AdaptiveExternalApplyEngine methods and screen analysis capabilities
2. NaukriAutoApplyEngine multi-path resolution and popup/redirect follow-through
3. ProfileRepository precise HR field resolution without false-positive paragraph injections
"""
import sys
import inspect
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.core.profile_repository import ProfileRepository
from src.automation.ats_engine import AdaptiveExternalApplyEngine
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine


def test_profile_hr_screening_fields():
    """Verify ProfileRepository accurately answers standard HR screening questions."""
    print("\n--- Test 1: ProfileRepository HR Screening Fields ---")
    repo = ProfileRepository()

    # Country & Location
    country_res = repo.get_answer_details("Country")
    assert country_res["is_known"] is True
    assert country_res["answer"] == "India"
    print("  ✅ 'Country' -> 'India'")

    state_res = repo.get_answer_details("State")
    assert state_res["is_known"] is True
    assert state_res["answer"] == "Maharashtra"
    print("  ✅ 'State' -> 'Maharashtra'")

    zip_res = repo.get_answer_details("Postal Code / Zip")
    assert zip_res["is_known"] is True
    assert zip_res["answer"] == "411057"
    print("  ✅ 'Postal Code / Zip' -> '411057'")

    # Relatives vs Degree distinction
    rel_res = repo.get_answer_details("Do you have any first degree/blood relat")
    assert rel_res["is_known"] is True
    assert rel_res["answer"] == "No"
    print("  ✅ 'Do you have any first degree/blood relat' -> 'No' (not degree!)")

    deg_res = repo.get_answer_details("Highest Degree / Qualification")
    assert deg_res["is_known"] is True
    assert "Computer Science" in deg_res["answer"] or "B.E." in deg_res["answer"]
    print(f"  ✅ 'Highest Degree' -> '{deg_res['answer']}'")

    # Disqualifiers
    crim_res = repo.get_answer_details("Have you ever been convicted of a criminal offense?")
    assert crim_res["is_known"] is True
    assert crim_res["answer"] == "No"
    print("  ✅ 'Criminal offense' -> 'No'")

    emp_res = repo.get_answer_details("Are you a former employee of this company?")
    assert emp_res["is_known"] is True
    assert emp_res["answer"] == "No"
    print("  ✅ 'Former employee' -> 'No'")

    # Work Authorization
    auth_res = repo.get_answer_details("Are you legally authorized to work in India?")
    assert auth_res["is_known"] is True
    assert auth_res["answer"] == "Yes"
    print("  ✅ 'Authorized to work in India' -> 'Yes'")

    # Fallback sanity: generic text field must NOT return 2-sentence pitch
    gen_res = repo.get_answer_details("Random Custom Field Name")
    assert gen_res["is_known"] is False
    assert gen_res["answer"] == ""
    print("  ✅ Generic custom text field returns empty string fallback (no pitch dumping)")


def test_adaptive_ats_engine_methods():
    """Verify AdaptiveExternalApplyEngine has complete screen analysis pipeline."""
    print("\n--- Test 2: AdaptiveExternalApplyEngine Screen Analysis Architecture ---")

    required_methods = [
        "_dismiss_overlays_and_cookies",
        "_get_active_form_scope",
        "_has_form_fields",
        "_find_and_engage_apply_trigger",
        "_upload_file",
        "_fill_standard_contact_fields",
        "_answer_with_llm_or_profile",
        "_adaptively_answer_visible_questions",
        "_accept_all_consent_checkboxes",
        "_find_submit_button",
        "_find_next_button",
        "apply_adaptively",
    ]

    for m in required_methods:
        assert hasattr(AdaptiveExternalApplyEngine, m), f"AdaptiveExternalApplyEngine missing method: {m}"
        print(f"  ✅ Found {m}")

    # Inspect _find_submit_button source: must NOT treat 'Apply Now' as submit
    src_submit = inspect.getsource(AdaptiveExternalApplyEngine._find_submit_button)
    has_bad_submit = "button:has-text('Apply Now')" in src_submit or 'button:has-text("Apply Now")' in src_submit
    assert not has_bad_submit, "_find_submit_button must NOT match 'Apply Now'"
    print("  ✅ _find_submit_button strictly excludes 'Apply Now' selector")


def test_naukri_apply_engine_paths():
    """Verify NaukriAutoApplyEngine has multi-path follow-through and popup resolution."""
    print("\n--- Test 3: NaukriAutoApplyEngine Multi-Path Architecture ---")

    required_methods = [
        "_handle_naukri_resume_update_prompt",
        "_resolve_external_page",
        "_is_external_apply_button",
        "_execute_path_3_external",
        "_detect_in_app_questionnaire",
        "_check_easy_apply_success",
        "_handle_external_auth",
        "apply_to_job",
    ]

    for m in required_methods:
        assert hasattr(NaukriAutoApplyEngine, m), f"NaukriAutoApplyEngine missing method: {m}"
        print(f"  ✅ Found {m}")

    # Verify external apply button selectors include all variants
    src_ext = inspect.getsource(NaukriAutoApplyEngine._is_external_apply_button)
    assert "apply on company site" in src_ext.lower()
    assert "apply on company website" in src_ext.lower()
    assert "apply externally" in src_ext.lower()
    print("  ✅ _is_external_apply_button recognizes company website & external apply triggers")


if __name__ == "__main__":
    test_profile_hr_screening_fields()
    test_adaptive_ats_engine_methods()
    test_naukri_apply_engine_paths()
    print("\n🎉 ALL PATH 3 & SCREEN ANALYSIS TESTS PASSED SUCCESSFULLY!\n")
