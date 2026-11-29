import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from playwright.async_api import Page, ElementHandle

from config.settings import settings
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository
from src.core.llm_router import LLMRouter
from src.automation.pending_questions_manager import PendingQuestionsManager
from src.agents.screening_responder.question_agent import ScreeningQuestionAgent


class AdaptiveExternalApplyEngine:
    """Intelligent, site-adaptive Playwright automation engine for external career portals,
    ATS systems (Workday, Lever, Greenhouse, SmartRecruiters, Ashby, Taleo, Workable, BambooHR),
    and custom company application pages with React-Select comboboxes & dynamic questionnaires.
    """

    def __init__(self, page: Page, candidate_data: Dict[str, Any]):
        self.page = page
        self.candidate = candidate_data
        self.personal = candidate_data.get("personal", {})
        self.profile_repo = ProfileRepository()
        self.pending_mgr = PendingQuestionsManager()
        self.llm_router = LLMRouter()
        self.screening_agent = ScreeningQuestionAgent(
            llm_router=self.llm_router,
            profile_repo=self.profile_repo,
        )

    # =========================================================================
    # SCREEN & OVERLAY ANALYSIS
    # =========================================================================
    async def _dismiss_overlays_and_cookies(self, scope=None) -> None:
        """Analyze the screen for GDPR cookie banners, modal overlays, or popups and dismiss them."""
        target = scope or self.page
        cookie_selectors = [
            "#onetrust-accept-btn-handler",
            "button#onetrust-accept-btn-handler",
            ".cookie-accept",
            ".cc-dismiss",
            "[data-qa='cookie-accept']",
            "button:has-text('Accept All Cookies')",
            "button:has-text('Accept all')",
            "button:has-text('Accept Cookies')",
            "button:has-text('I Accept')",
            "button:has-text('I agree')",
            "button:has-text('Allow all')",
            "button:has-text('Got it')",
            "button:has-text('Agree & Proceed')",
            "button[aria-label='Accept cookies']",
        ]
        for sel in cookie_selectors:
            try:
                btn = await target.query_selector(sel)
                if btn and await btn.is_visible():
                    logger.info(f"Adaptive ATS: Dismissing cookie/overlay banner via selector: {sel}")
                    await btn.click(force=True)
                    await asyncio.sleep(0.5)
                    break
            except Exception:
                pass

    async def _get_active_form_scope(self) -> Tuple[Any, str]:
        """Analyze top-level page and all child iframes to locate the active form container."""
        if await self._has_form_fields(self.page):
            return self.page, "main_page"

        for idx, frame in enumerate(self.page.frames):
            try:
                if frame == self.page.main_frame:
                    continue
                if await self._has_form_fields(frame):
                    logger.info(f"Adaptive ATS: Located active application form inside iframe [{frame.url[:60]}]")
                    return frame, f"iframe_{idx}"
            except Exception:
                continue

        return self.page, "main_page"

    # =========================================================================
    # PORTAL TYPE DETECTION
    # =========================================================================
    async def detect_portal_type(self) -> str:
        """Analyze page URL, title, and DOM markers to identify the specific ATS architecture."""
        url = self.page.url.lower()

        if "myworkdayjobs.com" in url or "workday" in url or bool(await self.page.query_selector("[data-automation-id]")):
            return "workday"
        if "lever.co" in url or bool(await self.page.query_selector(".lever-form, [data-qa='btn-apply'], a[href*='lever.co']")):
            return "lever"
        if "greenhouse.io" in url or bool(await self.page.query_selector("#application_form, [data-qa='greenhouse'], a[href*='greenhouse.io']")):
            return "greenhouse"
        if "smartrecruiters.com" in url or "smrtr.io" in url or bool(await self.page.query_selector("smart-apply, [data-qa='smartrecruiters']")):
            return "smartrecruiters"
        if "ashbyhq.com" in url or bool(await self.page.query_selector("[class*='ashby'], a[href*='ashbyhq.com']")):
            return "ashby"
        if "workable.com" in url or bool(await self.page.query_selector("[data-ui='application-form']")):
            return "workable"
        if "taleo.net" in url or "oraclecloud.com" in url:
            return "taleo"
        if "bamboohr.com" in url:
            return "bamboohr"

        for frame in self.page.frames:
            f_url = frame.url.lower()
            if "greenhouse.io" in f_url:
                return "greenhouse"
            if "lever.co" in f_url:
                return "lever"
            if "smartrecruiters.com" in f_url:
                return "smartrecruiters"
            if "ashbyhq.com" in f_url:
                return "ashby"

        return "universal_custom"

    # =========================================================================
    # ADAPTIVE MULTI-STEP APPLICATION ORCHESTRATION
    # =========================================================================
    async def apply_adaptively(
        self,
        pdf_path: Path,
        is_dubai: bool = False,
        dry_run: bool = True,
        max_steps: int = 5,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute intelligent, screen-adaptive form filling across any ATS or custom portal."""
        await self.page.wait_for_load_state("domcontentloaded")
        await asyncio.sleep(2.0)
        await self._dismiss_overlays_and_cookies(self.page)

        portal_type = await self.detect_portal_type()
        logger.info(f"Adaptive ATS Engine: Detected portal architecture [{portal_type.upper()}] on {self.page.url[:70]}...")

        if portal_type == "lever":
            return await self._apply_lever_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run, job_info=job_info)
        elif portal_type == "greenhouse":
            return await self._apply_greenhouse_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run, job_info=job_info)
        elif portal_type == "smartrecruiters":
            return await self._apply_smartrecruiters_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run, job_info=job_info)
        elif portal_type == "ashby":
            return await self._apply_ashby_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run, job_info=job_info)

        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=max_steps,
            job_info=job_info,
        )

    # =========================================================================
    # UNIVERSAL MULTI-STEP & VALIDATION-AWARE ENGINE
    # =========================================================================
    async def _has_form_fields(self, scope=None) -> bool:
        """Check if any application form fields (inputs, file uploads, textareas) are visible in scope."""
        target = scope or self.page
        selectors = [
            "input[type='file']",
            "input[name*='name' i]",
            "input[id*='name' i]",
            "input[name*='email' i]",
            "input[type='email']",
            "textarea",
            "form input",
            "[data-automation-id='file-upload-input']",
        ]
        for sel in selectors:
            try:
                el = await target.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                pass
        return False

    async def _find_and_engage_apply_trigger(self, scope=None) -> bool:
        """Find and click the initial 'Apply Now' or 'Apply on company site' button to reveal the form."""
        target = scope or self.page
        triggers = [
            "[data-automation-id='job-apply-button']",
            "[data-automation-id='apply_button']",
            "button:has-text('Apply on company site')",
            "button:has-text('Apply for this job')",
            "button:has-text('Apply for this position')",
            "button:has-text('Apply Now')",
            "button:has-text('Apply Online')",
            "button:has-text('Apply')",
            "a:has-text('Apply on company site')",
            "a:has-text('Apply for this job')",
            "a:has-text('Apply for this position')",
            "a:has-text('Apply Now')",
            "a:has-text('Apply Online')",
            "a:has-text('Apply')",
            "[data-qa='btn-apply']",
            "[data-test='apply-button']",
            "a[href*='apply']",
            "button[id*='apply' i]",
        ]
        for sel in triggers:
            try:
                el = await target.query_selector(sel)
                if el and await el.is_visible():
                    txt = (await el.inner_text()).strip()
                    logger.info(f"Adaptive ATS: Engaging entry apply trigger: '{txt}' ({sel})")
                    await el.scroll_into_view_if_needed()
                    await el.click(force=True)
                    await asyncio.sleep(2.5)
                    await self.page.wait_for_load_state("domcontentloaded")
                    return True
            except Exception as e:
                logger.debug(f"Trigger {sel} failed: {e}")
        return False

    async def _capture_proof_screenshot(self, prefix: str = "ats_verification") -> Optional[str]:
        """Capture full-page screenshot for verification or flagged question inspection."""
        settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        proof_file = settings.SCREENSHOTS_DIR / f"{prefix}_{timestamp}.png"
        try:
            await self.page.screenshot(path=str(proof_file), full_page=True)
            return str(proof_file)
        except Exception as sc_err:
            logger.debug(f"Adaptive ATS screenshot capture failed: {sc_err}")
            return None

    async def _scan_screen_validation_errors(self, scope=None) -> List[Dict[str, Any]]:
        """Analyze the visible screen for genuinely visible required-field warnings and validation errors."""
        target = scope or self.page
        found_errors: List[Dict[str, Any]] = []
        seen_prompts: set = set()

        # Run single precision DOM pass that checks rendered innerText + visibility (immune to hidden error nodes)
        try:
            raw_errors = await target.evaluate(
                """() => {
                    const results = [];
                    const seen = new Set();
                    const isVis = (el) => {
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                        return !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                    };
                    const extractContainerInfo = (node) => {
                        const container = node.closest('.field, .form-group, .select-shell, fieldset, [class*="question"]');
                        if (!container) return { prompt: '', choices: [], field_type: 'input' };
                        const lbl = container.querySelector('label');
                        let prompt = lbl ? (lbl.innerText || '').trim() : '';
                        if (!prompt) prompt = node.getAttribute('aria-label') || '';
                        prompt = prompt.replace(/[*:]+$/, '').trim();
                        const sel = container.querySelector('select');
                        let choices = [];
                        let field_type = 'input';
                        if (sel) {
                            field_type = 'select';
                            choices = Array.from(sel.options).map(o => o.innerText.trim()).filter(Boolean);
                        } else if (container.querySelector('[role="combobox"], [class*="select__control"]')) {
                            field_type = 'combobox';
                        }
                        return { prompt, choices, field_type, container };
                    };

                    // 1. Check visible leaf error elements / error classes
                    const errNodes = document.querySelectorAll('.field-error, .error-message, [class*="error-text"], [class*="fieldError"], span, div, p');
                    const errRegex = /(this field is required|field is required|please enter a valid|please select|is required\\.?$)/i;
                    for (const el of errNodes) {
                        if (!isVis(el)) continue;
                        // Only check leaf-like text elements so we don't match outer wrappers
                        if (el.children.length > 1) continue;
                        const txt = (el.innerText || '').trim();
                        if (!txt || txt.length > 120 || !errRegex.test(txt)) continue;
                        const info = extractContainerInfo(el);
                        if (info.prompt && !seen.has(info.prompt.toLowerCase())) {
                            seen.add(info.prompt.toLowerCase());
                            results.push({ prompt: info.prompt, choices: info.choices, error_text: txt, element: info.field_type });
                        }
                    }

                    // 2. Check visible [aria-invalid="true"] controls that are empty or show 'Select...'
                    const invalidEls = document.querySelectorAll('[aria-invalid="true"]');
                    for (const el of invalidEls) {
                        if (!isVis(el)) continue;
                        const val = (el.value || '').trim();
                        if (val) continue;
                        const info = extractContainerInfo(el);
                        if (info.prompt && !seen.has(info.prompt.toLowerCase())) {
                            seen.add(info.prompt.toLowerCase());
                            results.push({ prompt: info.prompt, choices: info.choices, error_text: 'Required field invalid/empty', element: info.field_type });
                        }
                    }
                    return results;
                }"""
            )
            for item in (raw_errors or []):
                p = item.get("prompt", "")
                if p and p.lower() not in seen_prompts:
                    seen_prompts.add(p.lower())
                    found_errors.append({
                        "prompt": p,
                        "choices": item.get("choices", []),
                        "error_text": item.get("error_text", "This field is required"),
                        "element": item.get("element", "input"),
                        "reasoning": f"Form validation blocked submission: '{item.get('error_text', 'This field is required')[:80]}'",
                    })
        except Exception as e:
            logger.debug(f"Validation DOM scan error: {e}")

        if found_errors:
            logger.warning(f"[VALIDATION-SCAN] Detected {len(found_errors)} unresolved validation warning(s): {[e['prompt'] for e in found_errors]}")
        return found_errors

    async def _extract_error_field_context(self, err_el: ElementHandle, scope=None) -> Dict[str, Any]:
        """Trace a validation error element back to its question label and selectable choices."""
        target = scope or self.page
        try:
            info = await err_el.evaluate(
                """(node) => {
                    const container = node.closest('.field, .form-group, .select-shell, [class*="field"], [class*="question"], fieldset, div:has(> label)');
                    if (!container) return { prompt: '', choices: [], field_type: 'input' };
                    const lbl = container.querySelector('label');
                    let prompt = lbl ? lbl.innerText.trim() : '';
                    if (!prompt) {
                        const aria = node.getAttribute('aria-label') || '';
                        prompt = aria;
                    }
                    const sel = container.querySelector('select');
                    let choices = [];
                    let field_type = 'input';
                    if (sel) {
                        field_type = 'select';
                        choices = Array.from(sel.options).map(o => o.innerText.trim()).filter(Boolean);
                    } else if (container.querySelector('[role="combobox"], [class*="select__control"]')) {
                        field_type = 'combobox';
                    }
                    return { prompt: prompt.replace(/[*:]+$/, '').trim(), choices, field_type };
                }"""
            )
            if info and info.get("prompt"):
                return info
        except Exception:
            pass

        ctx = await self._extract_element_context(err_el, scope=target)
        return {"prompt": ctx.get("prompt", ""), "choices": [], "field_type": "input"}

    async def _execute_universal_multistep_flow(
        self,
        pdf_path: Path,
        is_dubai: bool,
        dry_run: bool,
        max_steps: int,
        job_info: Optional[Dict[str, Any]] = None,
        portal_type: str = "universal_custom",
        submit_selector: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Iteratively analyze screen layout, upload resume, populate candidate profile,
        answer questionnaires via ScreeningQuestionAgent, and verify zero validation warnings.
        """
        report = {
            "portal_type": portal_type,
            "steps_completed": 0,
            "fields_filled": [],
            "questions_answered": [],
            "ai_inferred_questions": [],
            "unknown_questions": [],
            "errors": [],
            "resume_uploaded": False,
            "status": "applied",
            "message": "",
            "proof_screenshot": None,
        }

        scope, scope_name = await self._get_active_form_scope()

        has_fields = await self._has_form_fields(scope)
        if not has_fields:
            logger.info("Adaptive ATS: No form fields visible on landing page. Searching for apply entry trigger...")
            triggered = await self._find_and_engage_apply_trigger(self.page)
            if triggered:
                await asyncio.sleep(2.5)
                scope, scope_name = await self._get_active_form_scope()

        for step_idx in range(1, max_steps + 1):
            logger.info(f"Adaptive ATS [{portal_type.upper()}]: Analyzing screen at Step {step_idx} of {max_steps} (Scope: {scope_name})...")
            await self._dismiss_overlays_and_cookies(scope)
            await asyncio.sleep(1.2)

            if not await self._has_form_fields(scope):
                scope, scope_name = await self._get_active_form_scope()

            # A. Upload candidate persistent resume
            if not report["resume_uploaded"]:
                uploaded = await self._upload_file(pdf_path, scope=scope)
                if uploaded:
                    report["resume_uploaded"] = True
                    report["fields_filled"].append("resume_pdf")

            # B. Fill standard personal fields (strictly skipping ARIA comboboxes)
            std_fields = await self._fill_standard_contact_fields(scope=scope, is_dubai=is_dubai)
            report["fields_filled"].extend(std_fields)

            # C. Discover & answer custom inputs, selects, radios, AND React-Select comboboxes
            step_qa = await self._adaptively_answer_visible_questions(
                scope=scope, is_dubai=is_dubai, job_info=job_info
            )
            report["questions_answered"].extend(step_qa.get("answered", []))
            report["ai_inferred_questions"].extend(step_qa.get("ai_inferred", []))
            if step_qa.get("unknown"):
                report["unknown_questions"].extend(step_qa["unknown"])

            # D. Auto-check consent checkboxes
            await self._accept_all_consent_checkboxes(scope=scope)
            report["steps_completed"] = step_idx

            # E. Scan for any pre-existing or live validation errors before proceeding
            val_errors = await self._scan_screen_validation_errors(scope=scope)
            if val_errors:
                self._merge_unique_unknowns(report["unknown_questions"], val_errors)
                report["errors"].extend([ve["prompt"] for ve in val_errors])

            # F. Check for Final Submit Button
            submit_btn = None
            if submit_selector:
                try:
                    cand = await scope.query_selector(submit_selector)
                    if cand and await cand.is_visible():
                        submit_btn = cand
                except Exception:
                    pass
            if not submit_btn:
                submit_btn = await self._find_submit_button(scope=scope)

            if submit_btn and await submit_btn.is_visible():
                btn_txt = (await submit_btn.inner_text() or "Submit").strip()
                logger.info(f"Adaptive ATS: Located final Submit button ('{btn_txt}') on step {step_idx}.")

                # Always check if there are flagged/incapable questions or red validation errors!
                if report["unknown_questions"]:
                    proof = await self._capture_proof_screenshot(prefix=f"{portal_type}_flagged")
                    report["proof_screenshot"] = proof
                    flagged_names = ", ".join(q["prompt"][:45] for q in report["unknown_questions"][:3])
                    report["status"] = "needs_user_answer"
                    report["message"] = (
                        f"Paused before submit: {len(report['unknown_questions'])} question(s) flagged for your input ({flagged_names})."
                    )
                    logger.warning(f"Adaptive ATS: {report['message']}")
                    return report

                if dry_run:
                    report["proof_screenshot"] = await self._capture_proof_screenshot(prefix=f"{portal_type}_dryrun")
                    report["status"] = "applied"
                    report["message"] = (
                        f"Adaptive {portal_type.upper()} form populated across {step_idx} step(s) with 0 missing required fields. "
                        f"({len(report['ai_inferred_questions'])} AI-inferred answers ready for review)."
                    )
                    logger.info("Adaptive ATS: Safe dry-run verified cleanly without red warnings.")
                    return report
                else:
                    logger.info("Adaptive ATS: Live Mode. Clicking Submit button...")
                    try:
                        await submit_btn.scroll_into_view_if_needed()
                        await submit_btn.click()
                        await asyncio.sleep(4)

                        # Post-Submit Check: Did red validation errors block the form from submitting?!
                        post_errors = await self._scan_screen_validation_errors(scope=scope)
                        if post_errors:
                            self._merge_unique_unknowns(report["unknown_questions"], post_errors)
                            report["errors"].extend([ve["prompt"] for ve in post_errors])
                            report["proof_screenshot"] = await self._capture_proof_screenshot(prefix=f"{portal_type}_validation_blocked")
                            flagged_names = ", ".join(q["prompt"][:45] for q in report["unknown_questions"][:3])
                            report["status"] = "needs_user_answer"
                            report["message"] = (
                                f"Submission blocked by red validation errors on {len(post_errors)} field(s): {flagged_names}. "
                                f"Flagged to Dashboard Action Center."
                            )
                            logger.error(f"Adaptive ATS: {report['message']}")
                            return report

                        report["proof_screenshot"] = await self._capture_proof_screenshot(prefix=f"{portal_type}_submitted")
                        report["status"] = "applied"
                        report["message"] = f"External {portal_type.upper()} application submitted successfully across {step_idx} step(s)."
                        return report
                    except Exception as e:
                        logger.error(f"Adaptive ATS: Error clicking submit button: {e}")
                        report["errors"].append(str(e))
                        report["status"] = "failed"
                        report["message"] = f"Failed to click submit button: {e}"
                        return report

            # G. Check for Next / Continue / Proceed button
            next_btn = await self._find_next_button(scope=scope)
            if next_btn and await next_btn.is_visible():
                btn_text = (await next_btn.inner_text()).strip()
                logger.info(f"Adaptive ATS: Advancing to next step using '{btn_text}' button...")
                try:
                    await next_btn.scroll_into_view_if_needed()
                    await next_btn.click()
                    await asyncio.sleep(2.5)
                    await self.page.wait_for_load_state("domcontentloaded")
                    continue
                except Exception as step_err:
                    logger.warning(f"Adaptive ATS: Failed clicking progression button: {step_err}")
                    break
            else:
                logger.info("Adaptive ATS: No further progression buttons identified. Form analysis cycle complete.")
                break

        # Final status evaluation if loop exited without hitting Submit
        if report["unknown_questions"]:
            report["proof_screenshot"] = await self._capture_proof_screenshot(prefix=f"{portal_type}_flagged")
            report["status"] = "needs_user_answer"
            flagged_names = ", ".join(q["prompt"][:45] for q in report["unknown_questions"][:3])
            report["message"] = f"Paused: {len(report['unknown_questions'])} unanswered field(s) flagged ({flagged_names})."
        elif not report["message"]:
            report["proof_screenshot"] = await self._capture_proof_screenshot(prefix=f"{portal_type}_complete")
            report["status"] = "applied"
            report["message"] = f"Adaptive {portal_type.upper()} form populated across {report['steps_completed']} step(s)."

        return report

    @staticmethod
    def _merge_unique_unknowns(target_list: List[Dict[str, Any]], new_items: List[Dict[str, Any]]) -> None:
        """Append items without duplicating prompt keys."""
        existing = {x.get("prompt", "").strip().lower() for x in target_list}
        for item in new_items:
            p = (item.get("prompt") or "").strip().lower()
            if p and p not in existing:
                existing.add(p)
                target_list.append(item)

    # =========================================================================
    # FIELD DISCOVERY & AGENT-POWERED QUESTION SOLVER
    # =========================================================================
    async def _answer_with_llm_or_profile(
        self,
        prompt: str,
        choices: Optional[List[str]] = None,
        is_dubai: bool = False,
        is_textarea: bool = False,
        field_type: str = "text",
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Delegate screening question resolution to ProfileRepository & ScreeningQuestionAgent."""
        effective_type = "textarea" if is_textarea else field_type
        return await self.screening_agent.answer_question(
            question=prompt,
            choices=choices,
            field_type=effective_type,
            is_dubai=is_dubai,
            job_info=job_info,
        )

    async def _adaptively_answer_visible_questions(
        self,
        scope=None,
        is_dubai: bool = False,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Scan all visible interactive elements (textareas, text inputs, selects,
        ARIA/React-Select comboboxes, radio groups) and resolve via ScreeningQuestionAgent.
        """
        target = scope or self.page
        results: Dict[str, List[Dict[str, Any]]] = {"answered": [], "ai_inferred": [], "unknown": []}

        # 1. Textareas (open-ended questions / cover pitches)
        textareas = await target.query_selector_all("textarea:visible")
        for ta in textareas:
            try:
                curr_val = (await ta.input_value() or "").strip()
                if curr_val:
                    continue

                ctx = await self._extract_element_context(ta, scope=target)
                prompt = ctx["prompt"]
                if not prompt:
                    continue

                logger.info(f"Adaptive ATS: Detected open-ended question: '{prompt[:60]}...'")
                res = await self._answer_with_llm_or_profile(
                    prompt=prompt, is_dubai=is_dubai, is_textarea=True, field_type="textarea", job_info=job_info
                )
                if res["capable"] and res["answer"]:
                    await ta.fill(res["answer"])
                    entry = {"prompt": prompt, "answer": res["answer"], "reasoning": res.get("reasoning", ""), "confidence": res.get("confidence", 0.9)}
                    results["answered"].append(entry)
                    if res.get("needs_human_review"):
                        results["ai_inferred"].append(entry)
                else:
                    results["unknown"].append({"prompt": prompt, "element": "textarea", "choices": [], "reasoning": res.get("reasoning", "")})
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling textarea: {e}")

        # 2. Plain Text / Number Inputs (strictly EXCLUDING React-Select / ARIA combobox inputs!)
        inputs = await target.query_selector_all(
            "input[type='text']:visible, input[type='number']:visible, input:not([type]):visible"
        )
        for inp in inputs:
            try:
                role = (await inp.get_attribute("role") or "").lower()
                cls_attr = (await inp.get_attribute("class") or "").lower()
                aria_auto = (await inp.get_attribute("aria-autocomplete") or "").lower()
                # Skip custom combobox search inputs! Handled separately in Step 5
                if role == "combobox" or "select__input" in cls_attr or aria_auto == "list":
                    continue

                curr_val = (await inp.input_value() or "").strip()
                if curr_val:
                    continue

                ctx = await self._extract_element_context(inp, scope=target)
                prompt = ctx["prompt"]
                if not prompt or len(prompt) < 3:
                    continue

                if any(k in prompt.lower() for k in [
                    "first name", "last name", "full name", "email", "phone", "mobile",
                    "linkedin", "github", "portfolio", "website", "search"
                ]):
                    continue

                inp_type = (await inp.get_attribute("type") or "text").lower()
                res = await self._answer_with_llm_or_profile(
                    prompt=prompt, is_dubai=is_dubai, is_textarea=False, field_type=inp_type, job_info=job_info
                )

                if res["capable"] and res["answer"]:
                    logger.info(f"Adaptive ATS: Answering custom field '{prompt[:45]}' -> '{res['answer']}'")
                    await inp.fill(str(res["answer"]))
                    entry = {"prompt": prompt, "answer": str(res["answer"]), "reasoning": res.get("reasoning", ""), "confidence": res.get("confidence", 0.9)}
                    results["answered"].append(entry)
                    if res.get("needs_human_review"):
                        results["ai_inferred"].append(entry)
                else:
                    results["unknown"].append({
                        "prompt": prompt,
                        "element": "input",
                        "choices": [],
                        "reasoning": res.get("reasoning", "Agent marked incapable of answering custom text input."),
                    })
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling text input: {e}")

        # 3. Native Select Dropdowns (<select>)
        selects = await target.query_selector_all("select:visible")
        for sel in selects:
            try:
                ctx = await self._extract_element_context(sel, scope=target)
                prompt = ctx["prompt"]
                options = await sel.query_selector_all("option")
                opt_texts = [(await o.inner_text()).strip() for o in options if (await o.inner_text()).strip()]

                if not prompt or not opt_texts:
                    continue

                res = await self._answer_with_llm_or_profile(
                    prompt=prompt, choices=opt_texts, is_dubai=is_dubai, is_textarea=False, field_type="select", job_info=job_info
                )
                chosen_opt = res.get("answer") if res["capable"] else None

                matched_val = None
                if chosen_opt:
                    for opt in options:
                        t = (await opt.inner_text()).strip()
                        v = await opt.get_attribute("value") or t
                        if chosen_opt.lower() == t.lower() or chosen_opt.lower() in t.lower() or t.lower() in chosen_opt.lower():
                            matched_val = v
                            break

                if matched_val:
                    logger.info(f"Adaptive ATS: Selecting native dropdown '{prompt[:40]}' -> '{chosen_opt}'")
                    await sel.select_option(value=matched_val)
                    entry = {"prompt": prompt, "answer": chosen_opt, "choices": opt_texts, "reasoning": res.get("reasoning", ""), "confidence": res.get("confidence", 0.9)}
                    results["answered"].append(entry)
                    if res.get("needs_human_review"):
                        results["ai_inferred"].append(entry)
                else:
                    results["unknown"].append({
                        "prompt": prompt,
                        "element": "select",
                        "choices": opt_texts,
                        "reasoning": res.get("reasoning", "Could not select confident dropdown option."),
                    })
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling select: {e}")

        # 4. Radio Groups (input[type='radio'])
        radio_groups = await self._group_radio_buttons(scope=target)
        for group_name, group_radios in radio_groups.items():
            try:
                already_checked = any([await r["element"].is_checked() for r in group_radios])
                if already_checked:
                    continue

                prompt = group_radios[0]["prompt"]
                choices = [r["label"] for r in group_radios if r["label"]]

                res = await self._answer_with_llm_or_profile(
                    prompt=prompt, choices=choices, is_dubai=is_dubai, is_textarea=False, field_type="radio", job_info=job_info
                )
                target_choice = res.get("answer") if res["capable"] else ""

                clicked = False
                for r in group_radios:
                    lbl = r["label"]
                    if target_choice and (target_choice.lower() in lbl.lower() or lbl.lower() in target_choice.lower()):
                        await r["element"].check()
                        logger.info(f"Adaptive ATS: Checked radio '{lbl}' for '{prompt[:40]}'")
                        entry = {"prompt": prompt, "answer": lbl, "choices": choices, "reasoning": res.get("reasoning", ""), "confidence": res.get("confidence", 0.9)}
                        results["answered"].append(entry)
                        if res.get("needs_human_review"):
                            results["ai_inferred"].append(entry)
                        clicked = True
                        break

                if not clicked:
                    results["unknown"].append({
                        "prompt": prompt,
                        "element": "radio",
                        "choices": choices,
                        "reasoning": res.get("reasoning", "Agent could not determine confident radio selection."),
                    })
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling radio group: {e}")

        # 5. Custom ARIA Comboboxes & React-Select Dropdowns (Greenhouse, Ashby, Lever, Workday)
        combo_res = await self._handle_custom_dropdowns(scope=target, is_dubai=is_dubai, job_info=job_info)
        results["answered"].extend(combo_res.get("answered", []))
        results["ai_inferred"].extend(combo_res.get("ai_inferred", []))
        results["unknown"].extend(combo_res.get("unknown", []))

        return results

    async def _handle_custom_dropdowns(
        self,
        scope=None,
        is_dubai: bool = False,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Detect, open, extract live choices, and fill custom React-Select / ARIA combobox dropdowns."""
        target = scope or self.page
        out: Dict[str, List[Dict[str, Any]]] = {"answered": [], "ai_inferred": [], "unknown": []}
        seen_prompts: set = set()

        combo_selectors = [
            "[class*='select__control']:visible",
            "input[role='combobox']:visible",
            "button[aria-haspopup='listbox']:visible",
            "div[role='combobox']:visible",
        ]

        candidates: List[ElementHandle] = []
        for sel in combo_selectors:
            try:
                els = await target.query_selector_all(sel)
                candidates.extend(els)
            except Exception:
                pass

        for combo in candidates:
            try:
                if not await combo.is_visible():
                    continue

                ctx = await self._extract_element_context(combo, scope=target)
                prompt = ctx["prompt"]
                if not prompt or len(prompt) < 2:
                    continue

                p_key = prompt.lower().strip()
                if p_key in seen_prompts:
                    continue
                seen_prompts.add(p_key)

                # Check if combobox already holds a valid non-placeholder selection (e.g. "+91" Country Phone code)
                curr_state = await combo.evaluate(
                    """(node) => {
                        const container = node.closest('[class*="select__control"], .select-shell, .field') || node;
                        const singleVal = container.querySelector('[class*="singleValue"], [class*="single-value"]');
                        if (singleVal && singleVal.innerText.trim()) return singleVal.innerText.trim();
                        if (node.tagName === 'BUTTON') return node.innerText.trim();
                        if (node.value && node.value.trim()) return node.value.trim();
                        return '';
                    }"""
                )
                curr_l = (curr_state or "").strip().lower()
                if curr_l and curr_l not in ("select...", "select", "choose...", "choose", "-- select --", "none"):
                    logger.debug(f"Adaptive ATS: Skipping already-selected combobox '{prompt[:40]}' (val='{curr_state}')")
                    continue

                # Open dropdown to inspect live rendered options
                await combo.scroll_into_view_if_needed()
                await combo.click(force=True)
                await asyncio.sleep(0.45)

                option_els = await self.page.query_selector_all(
                    "div[id*='-option-']:visible, .select__option:visible, [role='listbox'] [role='option']:visible, ul[role='listbox'] li:visible"
                )
                if not option_els and target != self.page:
                    option_els = await target.query_selector_all(
                        "div[id*='-option-']:visible, .select__option:visible, [role='listbox'] [role='option']:visible, ul[role='listbox'] li:visible"
                    )

                opt_pairs: List[Tuple[str, ElementHandle]] = []
                for oel in option_els:
                    otxt = (await oel.inner_text() or "").strip()
                    if otxt and otxt.lower() not in ("select...", "no options"):
                        opt_pairs.append((otxt, oel))

                opt_texts = [p[0] for p in opt_pairs]
                if not opt_texts:
                    # Dismiss menu if empty
                    await self.page.keyboard.press("Escape")
                    continue

                logger.info(f"Adaptive ATS: Combobox '{prompt[:50]}' live options: {opt_texts[:6]}")
                res = await self._answer_with_llm_or_profile(
                    prompt=prompt,
                    choices=opt_texts,
                    is_dubai=is_dubai,
                    is_textarea=False,
                    field_type="combobox",
                    job_info=job_info,
                )

                if res["capable"] and res["answer"]:
                    chosen_str = res["answer"]
                    clicked = False
                    for otxt, oel in opt_pairs:
                        if otxt.strip().lower() == chosen_str.strip().lower():
                            await oel.click(force=True)
                            clicked = True
                            break
                    if not clicked:
                        for otxt, oel in opt_pairs:
                            if chosen_str.lower() in otxt.lower() or otxt.lower() in chosen_str.lower():
                                await oel.click(force=True)
                                clicked = True
                                break

                    if clicked:
                        logger.info(f"Adaptive ATS: Selected combobox '{prompt[:45]}' -> '{chosen_str}'")
                        entry = {
                            "prompt": prompt,
                            "answer": chosen_str,
                            "choices": opt_texts,
                            "reasoning": res.get("reasoning", ""),
                            "confidence": res.get("confidence", 0.9),
                        }
                        out["answered"].append(entry)
                        if res.get("needs_human_review"):
                            out["ai_inferred"].append(entry)
                        await asyncio.sleep(0.3)
                        continue

                # Incapable or failed to click -> Close dropdown cleanly & flag to dashboard
                await self.page.keyboard.press("Escape")
                await asyncio.sleep(0.2)
                out["unknown"].append({
                    "prompt": prompt,
                    "element": "combobox",
                    "choices": opt_texts,
                    "reasoning": res.get("reasoning", "Agent could not determine a valid selection."),
                })
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling custom combobox: {e}")
                try:
                    await self.page.keyboard.press("Escape")
                except Exception:
                    pass

        return out

    # =========================================================================
    # ELEMENT CONTEXT & METADATA EXTRACTION
    # =========================================================================
    async def _extract_element_context(self, el: ElementHandle, scope=None) -> Dict[str, Any]:
        """Extract label, placeholder, aria-label, name, and parent container prompt text."""
        target = scope or self.page
        id_attr = await el.get_attribute("id") or ""
        name_attr = await el.get_attribute("name") or ""
        placeholder = await el.get_attribute("placeholder") or ""
        aria_label = await el.get_attribute("aria-label") or ""

        label_text = ""
        if id_attr:
            lbl = await target.query_selector(f"label[for='{id_attr}']")
            if lbl:
                label_text = (await lbl.inner_text()).strip()

        if not label_text:
            try:
                parent_lbl = await el.evaluate_handle("node => node.closest('label')")
                if parent_lbl:
                    label_text = (await parent_lbl.inner_text()).strip()
            except Exception:
                pass

        # Check enclosing container's <label> or header line (handles React-Select divs inside .field)
        container_label = ""
        try:
            container_label = await el.evaluate(
                """(node) => {
                    const container = node.closest('.field, .form-group, .select-shell, fieldset, [class*="question"], [class*="form-row"], .form-item');
                    if (!container) return '';
                    const lbl = container.querySelector('label');
                    if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
                    return container.innerText.split('\\n')[0].trim();
                }"""
            )
        except Exception:
            pass

        # Prefer explicit label tags over placeholder ('Select...')
        clean_placeholder = "" if placeholder.lower().strip() in ("select...", "select", "choose...") else placeholder
        prompt = label_text or container_label or aria_label or clean_placeholder or name_attr
        prompt = re.sub(r"[\*\:]+", "", prompt).strip()

        return {
            "prompt": prompt,
            "id": id_attr,
            "name": name_attr,
            "placeholder": placeholder,
            "label": label_text or container_label,
        }

    async def _group_radio_buttons(self, scope=None) -> Dict[str, List[Dict[str, Any]]]:
        """Group visible radio buttons by their name attribute or parent container."""
        target = scope or self.page
        radios = await target.query_selector_all("input[type='radio']:visible")
        groups: Dict[str, List[Dict[str, Any]]] = {}

        for r in radios:
            name = await r.get_attribute("name") or "unnamed_group"
            ctx = await self._extract_element_context(r, scope=target)
            lbl = ctx["label"] or ctx["placeholder"] or ""
            prompt = ctx["prompt"]

            if name not in groups:
                groups[name] = []
            groups[name].append({"element": r, "label": lbl, "prompt": prompt})

        return groups

    # =========================================================================
    # STANDARD CONTACT FIELDS POPULATOR
    # =========================================================================
    async def _fill_standard_contact_fields(self, scope=None, is_dubai: bool = False) -> List[str]:
        """Populate standard identity, contact, compensation, and social profile fields."""
        target = scope or self.page
        filled = []
        personal = self.personal
        full_name = personal.get("full_name", "Aneeket Deo")
        names = full_name.split(" ", 1)
        first_name = names[0]
        last_name = names[1] if len(names) > 1 else "Deo"
        email = personal.get("email", "aneeketdeowork@gmail.com")
        phone = personal.get("phone", "+919922425315")
        urls = self.candidate.get("urls", {})

        # 1. Full Name / First & Last Name
        if await self._fill_first([
            "input[name*='fullName' i]", "input[name='name' i]", "input#name",
            "input[placeholder*='Full Name' i]", "input[aria-label*='Full Name' i]",
            "[data-qa='name-input']",
        ], full_name, scope=target):
            filled.append("full_name")
        else:
            if await self._fill_first(["input[name*='first' i]", "input#first_name", "input[placeholder*='First Name' i]", "[data-automation-id*='firstName' i]"], first_name, scope=target):
                filled.append("first_name")
            if await self._fill_first(["input[name*='last' i]", "input#last_name", "input[placeholder*='Last Name' i]", "[data-automation-id*='lastName' i]"], last_name, scope=target):
                filled.append("last_name")

        # 2. Email
        if await self._fill_first([
            "input[type='email']", "input[name*='email' i]", "input#email",
            "input[placeholder*='Email' i]", "[data-automation-id='email']",
        ], email, scope=target):
            filled.append("email")

        # 3. Phone / Mobile
        if await self._fill_first([
            "input[type='tel']", "input[name*='phone' i]", "input[name*='mobile' i]",
            "input#phone", "input[placeholder*='Phone' i]", "[data-automation-id*='phone' i]",
        ], phone, scope=target):
            filled.append("phone")

        # 4. URLs (LinkedIn, GitHub, Portfolio)
        if await self._fill_first(["input[name*='linkedin' i]", "input[placeholder*='LinkedIn' i]", "[data-automation-id*='linkedin' i]"], urls.get("linkedin", "https://www.linkedin.com/in/aneeketdeo/"), scope=target):
            filled.append("linkedin")
        if await self._fill_first(["input[name*='github' i]", "input[placeholder*='GitHub' i]", "input[name*='git' i]"], urls.get("github", "https://github.com/AneeketDeo"), scope=target):
            filled.append("github")
        if await self._fill_first([
            "input[name*='portfolio' i]", "input[name*='website' i]",
            "input[placeholder*='Portfolio' i]", "input[placeholder*='Website' i]"
        ], urls.get("portfolio", ""), scope=target):
            filled.append("portfolio")

        # 5. Location / Address / City / Country (skipping ARIA combobox inputs)
        loc_city = "Dubai" if is_dubai else "Pune"
        country_name = "United Arab Emirates" if is_dubai else "India"
        await self._fill_first(["input[name*='city' i]", "input[placeholder*='City' i]", "[data-automation-id*='city' i]"], loc_city, scope=target)
        await self._fill_first(["input[name*='state' i]", "input[placeholder*='State' i]"], "Maharashtra", scope=target)
        await self._fill_first(["input[name*='country' i]:not([role='combobox'])", "input[placeholder*='Country' i]:not([role='combobox'])"], country_name, scope=target)
        await self._fill_first(["input[name*='postal' i]", "input[name*='zip' i]", "input[placeholder*='Postal' i]", "input[placeholder*='Zip' i]"], "411057", scope=target)
        await self._fill_first(["input[name*='address' i]", "input[placeholder*='Address' i]"], "Pune, Maharashtra, India", scope=target)

        # 6. Current Company & Title
        await self._fill_first(["input[name*='company' i]", "input[name*='employer' i]", "input[placeholder*='Current Company' i]"], self.candidate.get("experience", {}).get("current_company", "Enterprise AI Solutions"), scope=target)
        await self._fill_first(["input[name*='title' i]", "input[name*='designation' i]", "input[placeholder*='Current Title' i]"], self.candidate.get("experience", {}).get("current_designation", "GenAI Systems Engineer"), scope=target)
        notice_val = self.profile_repo.get_answer("notice period", is_dubai=is_dubai) or "Immediate Joiner"
        await self._fill_first(["input[name*='notice' i]", "input[placeholder*='Notice Period' i]"], notice_val, scope=target)

        # 7. Salary / Compensation
        salary_text = "AED 18,000 – 22,000 / month" if is_dubai else "18.5 LPA"
        await self._fill_first(["input[name*='salary' i]", "input[name*='ctc' i]", "input[placeholder*='Salary' i]"], salary_text, scope=target)

        return filled

    # =========================================================================
    # REPEATABLE ATS FLOWS: LEVER, GREENHOUSE, SMARTRECRUITERS, ASHBY
    # =========================================================================
    async def _apply_lever_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool, job_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Specialized Lever application handler (jobs.lever.co/*)."""
        logger.info("Lever Flow: Engaging full screen-analysis & validation pipeline...")
        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=3,
            job_info=job_info,
            portal_type="lever",
            submit_selector="button[data-qa='btn-submit'], button:has-text('Submit Application')",
        )

    async def _apply_greenhouse_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool, job_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Specialized Greenhouse application handler (boards.greenhouse.io/*)."""
        logger.info("Greenhouse Flow: Engaging full screen-analysis & validation pipeline...")
        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=3,
            job_info=job_info,
            portal_type="greenhouse",
            submit_selector="input#submit_app, button#submit_app, button:has-text('Submit application'), button:has-text('Submit Application')",
        )

    async def _apply_smartrecruiters_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool, job_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Specialized SmartRecruiters application handler (smartrecruiters.com/*)."""
        logger.info("SmartRecruiters Flow: Engaging full screen-analysis & validation pipeline...")
        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=4,
            job_info=job_info,
            portal_type="smartrecruiters",
            submit_selector="button[data-qa='apply-submit'], button:has-text('Submit')",
        )

    async def _apply_ashby_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool, job_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Specialized Ashby application handler (jobs.ashbyhq.com/*)."""
        logger.info("Ashby Flow: Engaging full screen-analysis & validation pipeline...")
        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=3,
            job_info=job_info,
            portal_type="ashby",
            submit_selector="button[type='submit']:has-text('Submit')",
        )

    # =========================================================================
    # HELPER ACTIONS: FILE UPLOAD, CHECKBOXES, BUTTONS
    # =========================================================================
    async def _upload_file(self, pdf_path: Path, scope=None) -> bool:
        """Locate file upload input or dropzone and attach candidate persistent PDF resume."""
        target = scope or self.page
        persistent_path = ProfileRepository.get_persistent_resume_path()
        target_path = pdf_path if (pdf_path and pdf_path.exists()) else persistent_path
        if not target_path or not target_path.exists():
            if persistent_path and persistent_path.exists():
                target_path = persistent_path
            else:
                logger.error(f"Cannot upload resume; PDF not found at {pdf_path}")
                return False

        logger.info(f"Adaptive ATS: Attaching candidate persistent resume: {target_path.name}")

        file_selectors = [
            "input[type='file']",
            "input[name*='resume' i]",
            "input[id*='resume' i]",
            "[data-qa='resume-upload']",
            "[data-automation-id='file-upload-input']",
        ]
        for sel in file_selectors:
            try:
                file_input = await target.query_selector(sel)
                if file_input:
                    await file_input.set_input_files(str(target_path))
                    logger.info(f"Adaptive ATS: Successfully uploaded resume ({target_path.name}) via selector '{sel}'.")
                    await asyncio.sleep(1.5)
                    return True
            except Exception as e:
                logger.debug(f"File selector {sel} notice: {e}")

        custom_buttons = [
            "button:has-text('Attach Resume')",
            "button:has-text('Upload Resume')",
            "button:has-text('Attach CV')",
            "button:has-text('Upload CV')",
            "[data-automation-id='file-upload-drop-zone']",
            ".dropzone",
        ]
        for sel in custom_buttons:
            try:
                btn = await target.query_selector(sel)
                if btn and await btn.is_visible():
                    async with self.page.expect_file_chooser(timeout=5000) as fc_info:
                        await btn.click(force=True)
                    fc = await fc_info.value
                    await fc.set_files(str(target_path))
                    logger.info(f"Adaptive ATS: Successfully uploaded resume via file chooser trigger '{sel}'.")
                    await asyncio.sleep(1.5)
                    return True
            except Exception:
                pass

        return False

    async def _accept_all_consent_checkboxes(self, scope=None) -> None:
        """Check all visible privacy, data consent, and terms of service checkboxes."""
        target = scope or self.page
        try:
            checkboxes = await target.query_selector_all("input[type='checkbox']:visible")
            for cb in checkboxes:
                try:
                    if not await cb.is_checked():
                        await cb.check()
                except Exception:
                    pass
        except Exception:
            pass

    async def _find_submit_button(self, scope=None) -> Optional[ElementHandle]:
        """Locate final submission button on current step. Must NOT treat 'Apply Now' as submit."""
        target = scope or self.page
        selectors = [
            "button[type='submit']:has-text('Submit Application')",
            "button:has-text('Submit Application')",
            "button:has-text('Submit application')",
            "button[type='submit']:has-text('Submit')",
            "button:has-text('Submit')",
            "input[type='submit'][value*='Submit Application' i]",
            "input[type='submit'][value*='Submit' i]",
            "[data-automation-id='bottom-navigation-submit-button']",
            "button#submit_app",
            "button:has-text('Send Application')",
            "button:has-text('Finish Application')",
            "[data-qa='btn-submit']",
        ]
        for sel in selectors:
            try:
                el = await target.query_selector(sel)
                if el and await el.is_visible():
                    return el
            except Exception:
                pass
        return None

    async def _find_next_button(self, scope=None) -> Optional[ElementHandle]:
        """Locate step progression button in multi-step application wizards."""
        target = scope or self.page
        selectors = [
            "button:has-text('Save & Continue')",
            "button:has-text('Save and Continue')",
            "button:has-text('Next Step')",
            "button:has-text('Next')",
            "button:has-text('Continue')",
            "button:has-text('Proceed')",
            "button:has-text('Review Application')",
            "[data-automation-id='bottom-navigation-next-button']",
            "a:has-text('Next')",
            "input[type='button'][value*='Next' i]",
        ]
        for sel in selectors:
            try:
                el = await target.query_selector(sel)
                if el and await el.is_visible():
                    return el
            except Exception:
                pass
        return None

    async def _fill_first(self, selectors: List[str], value: str, scope=None) -> bool:
        """Helper to fill the first matching visible selector (skips comboboxes and pre-filled fields)."""
        if not value:
            return False
        target = scope or self.page
        for selector in selectors:
            try:
                el = await target.query_selector(selector)
                if el and await el.is_visible():
                    role = (await el.get_attribute("role") or "").lower()
                    if role == "combobox":
                        continue
                    existing = (await el.input_value() or "").strip()
                    if existing:
                        return True
                    await el.fill(value)
                    return True
            except Exception:
                pass
        return False

    # Backwards-compatibility aliases
    async def fill_lever_application(self, pdf_path: Path, is_dubai: bool = False) -> bool:
        res = await self._apply_lever_flow(pdf_path, is_dubai=is_dubai, dry_run=True)
        return res["status"] in ("applied",)

    async def fill_greenhouse_application(self, pdf_path: Path, is_dubai: bool = False) -> bool:
        res = await self._apply_greenhouse_flow(pdf_path, is_dubai=is_dubai, dry_run=True)
        return res["status"] in ("applied",)

    async def fill_universal_application(self, pdf_path: Path, is_dubai: bool = False) -> Dict[str, Any]:
        return await self._execute_universal_multistep_flow(pdf_path, is_dubai=is_dubai, dry_run=True, max_steps=4)


# Backward-compatible alias
CustomATSEngine = AdaptiveExternalApplyEngine
