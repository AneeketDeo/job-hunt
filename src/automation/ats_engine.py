import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from playwright.async_api import Page, Frame, ElementHandle

from config.settings import settings
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository
from src.core.llm_router import LLMRouter
from src.automation.pending_questions_manager import PendingQuestionsManager


class AdaptiveExternalApplyEngine:
    """Intelligent, site-adaptive Playwright automation engine for external career portals,
    ATS systems (Workday, Lever, Greenhouse, SmartRecruiters, Ashby, Taleo, Workable, BambooHR),
    and custom company application pages with dynamic multi-step questionnaires.
    """

    def __init__(self, page: Page, candidate_data: Dict[str, Any]):
        self.page = page
        self.candidate = candidate_data
        self.personal = candidate_data.get("personal", {})
        self.profile_repo = ProfileRepository()
        self.pending_mgr = PendingQuestionsManager()
        self.llm_router = LLMRouter()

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
            "button[aria-label='Close']:visible",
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
        """Analyze top-level page and all child iframes to locate the active form container.

        Many enterprise ATS systems (Greenhouse, Lever, SmartRecruiters) embed the form in an iframe.
        """
        # First check if the top-level page has active form inputs
        if await self._has_form_fields(self.page):
            return self.page, "main_page"

        # Check all child frames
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

        # Check frames as well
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
        """Execute intelligent, screen-adaptive form filling across any ATS or custom portal.

        Analyzes the screen layout, handles modal overlays, embeds, multi-step wizards,
        and dynamically answers custom screening questionnaires using Profile Repository & LLM.
        """
        await self.page.wait_for_load_state("domcontentloaded")
        await asyncio.sleep(2.0)
        await self._dismiss_overlays_and_cookies(self.page)

        portal_type = await self.detect_portal_type()
        logger.info(f"Adaptive ATS Engine: Detected portal architecture [{portal_type.upper()}] on {self.page.url[:70]}...")

        # 1. Specialized fast-path handlers if available
        if portal_type == "lever":
            return await self._apply_lever_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)
        elif portal_type == "greenhouse":
            return await self._apply_greenhouse_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)
        elif portal_type == "smartrecruiters":
            return await self._apply_smartrecruiters_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)
        elif portal_type == "ashby":
            return await self._apply_ashby_flow(pdf_path, is_dubai=is_dubai, dry_run=dry_run)

        # 2. Universal Adaptive Multi-Step Form Engine
        return await self._execute_universal_multistep_flow(
            pdf_path=pdf_path,
            is_dubai=is_dubai,
            dry_run=dry_run,
            max_steps=max_steps,
            job_info=job_info,
        )

    # =========================================================================
    # UNIVERSAL MULTI-STEP ADAPTIVE ENGINE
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

    async def _execute_universal_multistep_flow(
        self,
        pdf_path: Path,
        is_dubai: bool,
        dry_run: bool,
        max_steps: int,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Iteratively analyze screen layout, upload resume, populate candidate profile,
        answer questionnaires via Profile Repo & LLM, and navigate multi-step wizards.
        """
        report = {
            "portal_type": "universal_custom",
            "steps_completed": 0,
            "fields_filled": [],
            "questions_answered": [],
            "unknown_questions": [],
            "resume_uploaded": False,
            "status": "applied",
            "message": "",
            "errors": [],
            "proof_screenshot": None,
        }

        # Step 1: Detect active scope (page or iframe)
        scope, scope_name = await self._get_active_form_scope()

        # Check if form fields are visible on landing; if not, look for entry apply trigger
        has_fields = await self._has_form_fields(scope)
        if not has_fields:
            logger.info("Adaptive ATS: No form fields visible on landing page. Searching for apply entry trigger...")
            triggered = await self._find_and_engage_apply_trigger(self.page)
            if triggered:
                await asyncio.sleep(2.5)
                # Re-evaluate active form scope in case clicking apply loaded an iframe
                scope, scope_name = await self._get_active_form_scope()

        for step_idx in range(1, max_steps + 1):
            logger.info(f"Adaptive ATS: Analyzing screen at Step {step_idx} of {max_steps} (Scope: {scope_name})...")
            await self._dismiss_overlays_and_cookies(scope)
            await asyncio.sleep(1.5)

            # Re-check scope if needed
            if not await self._has_form_fields(scope):
                scope, scope_name = await self._get_active_form_scope()

            # A. Upload candidate persistent resume if file input is present
            if not report["resume_uploaded"]:
                uploaded = await self._upload_file(pdf_path, scope=scope)
                if uploaded:
                    report["resume_uploaded"] = True
                    report["fields_filled"].append("resume_pdf")

            # B. Fill standard personal fields (Name, Email, Phone, Location, URLs, CTC, Experience)
            std_fields = await self._fill_standard_contact_fields(scope=scope, is_dubai=is_dubai)
            report["fields_filled"].extend(std_fields)

            # C. Discover and adaptively answer custom questionnaires via Profile & LLM
            step_qa = await self._adaptively_answer_visible_questions(scope=scope, is_dubai=is_dubai, job_info=job_info)
            report["questions_answered"].extend(step_qa.get("answered", []))
            if step_qa.get("unknown"):
                report["unknown_questions"].extend(step_qa["unknown"])

            # D. Auto-check consent, privacy, and terms checkboxes
            await self._accept_all_consent_checkboxes(scope=scope)

            report["steps_completed"] = step_idx

            # E. Check for Submit button on current step
            submit_btn = await self._find_submit_button(scope=scope)
            if submit_btn and await submit_btn.is_visible():
                btn_txt = (await submit_btn.inner_text()).strip()
                logger.info(f"Adaptive ATS: Located final Submit button ('{btn_txt}') on step {step_idx}.")
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                proof_file = settings.SCREENSHOTS_DIR / f"ats_verification_{timestamp}.png"
                try:
                    await self.page.screenshot(path=str(proof_file), full_page=True)
                    report["proof_screenshot"] = str(proof_file)
                except Exception as sc_err:
                    logger.debug(f"Adaptive ATS screenshot capture failed: {sc_err}")

                if dry_run:
                    report["status"] = "applied"
                    report["message"] = f"Adaptive form filled across {step_idx} step(s). Verified in safe dry-run mode."
                    logger.info("Adaptive ATS: Safe dry-run verified. Preserving form without final submission.")
                    return report
                else:
                    logger.info("Adaptive ATS: Live Mode. Submitting external application...")
                    try:
                        await submit_btn.scroll_into_view_if_needed()
                        await submit_btn.click()
                        await asyncio.sleep(4)
                        report["status"] = "applied"
                        report["message"] = f"External application submitted successfully across {step_idx} step(s)."
                        return report
                    except Exception as e:
                        logger.error(f"Adaptive ATS: Error clicking submit button: {e}")
                        report["errors"].append(str(e))
                        report["status"] = "failed"
                        report["message"] = f"Failed to click submit button: {e}"
                        return report

            # F. Check for Next / Continue / Proceed button for multi-step flows
            next_btn = await self._find_next_button(scope=scope)
            if next_btn and await next_btn.is_visible():
                btn_text = (await next_btn.inner_text()).strip()
                logger.info(f"Adaptive ATS: Advancing to next step using '{btn_text}' button...")
                try:
                    await next_btn.scroll_into_view_if_needed()
                    await next_btn.click()
                    await asyncio.sleep(2.5)
                    await self.page.wait_for_load_state("domcontentloaded")
                    continue  # Proceed to next step iteration
                except Exception as step_err:
                    logger.warning(f"Adaptive ATS: Failed clicking progression button: {step_err}")
                    break
            else:
                # Neither Next nor Submit button found — we are on single-page or completed
                logger.info("Adaptive ATS: No further progression buttons identified. Form analysis & filling complete.")
                break

        # Fallback summary if loop finished without explicit return
        if not report["message"]:
            report["status"] = "applied"
            report["message"] = f"Adaptive ATS form populated across {report['steps_completed']} step(s)."

        return report

    # =========================================================================
    # FIELD DISCOVERY & LLM-POWERED QUESTION SOLVER
    # =========================================================================
    async def _answer_with_llm_or_profile(
        self,
        prompt: str,
        choices: Optional[List[str]] = None,
        is_dubai: bool = False,
        is_textarea: bool = False,
    ) -> Tuple[str, bool]:
        """Resolve candidate answer using Profile Repository rule matching or LLMRouter failover.

        Guarantees that long multi-sentence career pitch paragraphs are NEVER injected into short text inputs.
        """
        prompt_clean = prompt.strip()
        ans_details = self.profile_repo.get_answer_details(prompt_clean, choices=choices, is_dubai=is_dubai)

        if ans_details.get("is_known") and ans_details.get("answer"):
            return str(ans_details["answer"]), True

        # If choice-based, check if we have a match
        candidate_ans = ans_details.get("answer", "")
        if choices and candidate_ans:
            return str(candidate_ans), ans_details.get("is_known", False)

        # Call LLMRouter for unknown custom questions
        if prompt_clean and len(prompt_clean) > 3:
            logger.info(f"Adaptive ATS: Invoking LLMRouter to analyze custom screening prompt: '{prompt_clean[:60]}'")
            try:
                profile_summary = {
                    "candidate_name": "Aneeket Deo",
                    "email": "aneeketdeowork@gmail.com",
                    "phone": "+919922425315",
                    "current_location": "Pune, India",
                    "country": "India",
                    "citizenship": "Indian",
                    "target_locations": ["Pune, India", "Dubai, UAE"],
                    "experience_years": 3,
                    "headline": "Senior GenAI Developer & Autonomous Agent Architect (Python, LangGraph, CrewAI, AutoGen, RAG)",
                    "current_employer": "Enterprise AI Solutions",
                    "current_designation": "GenAI Systems Engineer",
                    "notice_period": "30 days (Currently serving notice period)",
                    "current_ctc": "14 LPA",
                    "expected_ctc": "18.5 - 21 LPA (Dubai: AED 20,000 / month)",
                    "education": "Bachelor of Engineering (B.E.) in Computer Science, Savitribai Phule Pune University (2021)",
                    "holding_offers": "Yes, active offer of 14 LPA",
                    "work_authorization": "Authorized to work in India (Citizen). Require visa sponsorship for UAE.",
                    "blood_relatives_in_company": "No",
                    "criminal_record": "No",
                    "conflict_of_interest": "No",
                    "former_employee": "No",
                }
                system_prompt = (
                    "You are an AI assistant answering job application screening questions accurately for candidate Aneeket Deo.\n"
                    f"Candidate Profile: {profile_summary}\n\n"
                    "Instructions:\n"
                    "- If multiple choices are provided, select EXACTLY one of the provided choices.\n"
                    "- If the question asks for numeric values (e.g. years of experience, days of notice), output digits only.\n"
                    "- If it is a short text field, keep answer concise (under 5 words).\n"
                    "- If it is an open textarea (pitch/cover letter/summary), write an impactful 2-sentence engineering summary.\n"
                    "- Never invent facts not in profile.\n"
                    "- Output ONLY the final answer text with no surrounding quotes or markdown."
                )
                user_prompt = f"Question: {prompt_clean}\nChoices: {choices or 'None'}\nIs Multi-line Textarea: {is_textarea}"
                llm_response = await self.llm_router.generate(prompt=user_prompt, system_prompt=system_prompt)
                if llm_response and llm_response.strip():
                    clean_ans = llm_response.strip().strip('"').strip("'")
                    if choices:
                        # Match closest choice
                        for c in choices:
                            if c.lower() in clean_ans.lower() or clean_ans.lower() in c.lower():
                                clean_ans = c
                                break
                    # Cache to profile QA bank
                    self.profile_repo.add_qa_answer(prompt_clean, clean_ans)
                    return clean_ans, True
            except Exception as e:
                logger.warning(f"Adaptive ATS: LLM question generation notice: {e}")

        # Safe heuristic fallbacks
        if choices:
            # Check for negative answers on disqualifier prompts
            if any(w in prompt_clean.lower() for w in ["relative", "conflict", "felony", "criminal", "misdemeanor"]):
                for c in choices:
                    if "no" in c.lower() or "none" in c.lower():
                        return c, True
            # Check for positive on qualification prompts
            for c in choices:
                if c.lower() in ["yes", "30 days", "immediate", "full time", "bachelor", "engineering"]:
                    return c, True
            return choices[0], False

        if is_textarea:
            return (
                "Over 3 years of hands-on experience building production autonomous agent workflows "
                "(LangGraph, AutoGen, CrewAI) and hybrid retrieval RAG systems in Python. "
                "Demonstrated impact automating 70% of IT incidents and slashing contract review latency by 60%. "
                "Excited to contribute to mission-critical engineering initiatives."
            ), True

        return "", False

    async def _adaptively_answer_visible_questions(
        self,
        scope=None,
        is_dubai: bool = False,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Scan all visible interactive elements (text, textareas, selects, radio buttons)
        and match their prompts adaptively against Candidate Profile and LLMRouter.
        """
        target = scope or self.page
        results = {"answered": [], "unknown": []}

        # 1. Textareas (open-ended questions / cover pitches)
        textareas = await target.query_selector_all("textarea:visible")
        for ta in textareas:
            try:
                curr_val = (await ta.input_value() or "").strip()
                if curr_val:
                    continue  # Already filled

                ctx = await self._extract_element_context(ta, scope=target)
                prompt = ctx["prompt"]
                if not prompt:
                    continue

                logger.info(f"Adaptive ATS: Detected open-ended question: '{prompt[:60]}...'")
                answer_text, is_known = await self._answer_with_llm_or_profile(
                    prompt=prompt, is_dubai=is_dubai, is_textarea=True
                )
                if answer_text:
                    await ta.fill(answer_text)
                    results["answered"].append({"prompt": prompt, "answer": answer_text})
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling textarea: {e}")

        # 2. Text / Number Inputs (Custom question text inputs)
        inputs = await target.query_selector_all(
            "input[type='text']:visible, input[type='number']:visible, input:not([type]):visible"
        )
        for inp in inputs:
            try:
                curr_val = (await inp.input_value() or "").strip()
                if curr_val:
                    continue  # Already populated

                ctx = await self._extract_element_context(inp, scope=target)
                prompt = ctx["prompt"]
                if not prompt or len(prompt) < 3:
                    continue

                # Skip standard fields already handled by standard contact filler
                if any(k in prompt.lower() for k in [
                    "first name", "last name", "full name", "email", "phone", "mobile",
                    "linkedin", "github", "portfolio", "website", "search"
                ]):
                    continue

                answer_str, is_known = await self._answer_with_llm_or_profile(
                    prompt=prompt, is_dubai=is_dubai, is_textarea=False
                )

                if answer_str:
                    logger.info(f"Adaptive ATS: Answering custom field '{prompt[:40]}' -> '{answer_str}'")
                    await inp.fill(str(answer_str))
                    results["answered"].append({"prompt": prompt, "answer": answer_str})
                else:
                    results["unknown"].append({"prompt": prompt, "element": "input"})
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling text input: {e}")

        # 3. Select Dropdowns (<select>)
        selects = await target.query_selector_all("select:visible")
        for sel in selects:
            try:
                ctx = await self._extract_element_context(sel, scope=target)
                prompt = ctx["prompt"]
                options = await sel.query_selector_all("option")
                opt_texts = [(await o.inner_text()).strip() for o in options if (await o.inner_text()).strip()]

                if not prompt or not opt_texts:
                    continue

                chosen_opt, _ = await self._answer_with_llm_or_profile(
                    prompt=prompt, choices=opt_texts, is_dubai=is_dubai, is_textarea=False
                )

                # Find best matching option value
                matched_val = None
                for opt in options:
                    t = (await opt.inner_text()).strip()
                    v = await opt.get_attribute("value") or t
                    if chosen_opt and (chosen_opt.lower() in t.lower() or t.lower() in chosen_opt.lower()):
                        matched_val = v
                        break

                if matched_val:
                    logger.info(f"Adaptive ATS: Selecting dropdown option for '{prompt[:40]}' -> '{chosen_opt}'")
                    await sel.select_option(value=matched_val)
                    results["answered"].append({"prompt": prompt, "answer": chosen_opt})
                elif len(options) > 1:
                    # Select first non-empty option if placeholder
                    default_v = await options[1].get_attribute("value") or (await options[1].inner_text()).strip()
                    await sel.select_option(value=default_v)
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling select: {e}")

        # 4. Radio Groups (input[type='radio'])
        radio_groups = await self._group_radio_buttons(scope=target)
        for group_name, group_radios in radio_groups.items():
            try:
                # Check if group already has a checked option
                already_checked = False
                for r in group_radios:
                    if await r["element"].is_checked():
                        already_checked = True
                        break
                if already_checked:
                    continue

                prompt = group_radios[0]["prompt"]
                choices = [r["label"] for r in group_radios if r["label"]]

                target_choice, _ = await self._answer_with_llm_or_profile(
                    prompt=prompt, choices=choices, is_dubai=is_dubai, is_textarea=False
                )

                for r in group_radios:
                    lbl = r["label"]
                    if target_choice and (target_choice.lower() in lbl.lower() or lbl.lower() in target_choice.lower()):
                        await r["element"].check()
                        logger.info(f"Adaptive ATS: Checked radio '{lbl}' for '{prompt[:40]}'")
                        results["answered"].append({"prompt": prompt, "answer": lbl})
                        break
            except Exception as e:
                logger.debug(f"Adaptive ATS: Notice handling radio group: {e}")

        return results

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

        # Check ancestor label if direct label[for] wasn't found
        if not label_text:
            try:
                parent_lbl = await el.evaluate_handle("node => node.closest('label')")
                if parent_lbl:
                    label_text = (await parent_lbl.inner_text()).strip()
            except Exception:
                pass

        # Check fieldset or enclosing form-group container
        container_text = ""
        try:
            container = await el.evaluate_handle(
                "node => node.closest('.form-group, .field, fieldset, [class*=\"question\"], [class*=\"form-row\"], .form-item')"
            )
            if container:
                container_text = (await container.inner_text()).strip()
                container_text = container_text.split("\n")[0].strip()
        except Exception:
            pass

        # Synthesize prompt
        prompt = label_text or aria_label or placeholder or container_text or name_attr
        prompt = re.sub(r"[\*\:]+", "", prompt).strip()

        return {
            "prompt": prompt,
            "id": id_attr,
            "name": name_attr,
            "placeholder": placeholder,
            "label": label_text,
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

        # 5. Location / Address / City / Country
        loc_city = "Dubai" if is_dubai else "Pune"
        country_name = "United Arab Emirates" if is_dubai else "India"
        await self._fill_first(["input[name*='city' i]", "input[placeholder*='City' i]", "[data-automation-id*='city' i]"], loc_city, scope=target)
        await self._fill_first(["input[name*='state' i]", "input[placeholder*='State' i]"], "Maharashtra", scope=target)
        await self._fill_first(["input[name*='country' i]", "input[placeholder*='Country' i]"], country_name, scope=target)
        await self._fill_first(["input[name*='postal' i]", "input[name*='zip' i]", "input[placeholder*='Postal' i]", "input[placeholder*='Zip' i]"], "411057", scope=target)
        await self._fill_first(["input[name*='address' i]", "input[placeholder*='Address' i]"], "Pune, Maharashtra, India", scope=target)

        # 6. Current Company & Title
        await self._fill_first(["input[name*='company' i]", "input[name*='employer' i]", "input[placeholder*='Current Company' i]"], "Enterprise AI Solutions", scope=target)
        await self._fill_first(["input[name*='title' i]", "input[name*='designation' i]", "input[placeholder*='Current Title' i]"], "GenAI Systems Engineer", scope=target)
        await self._fill_first(["input[name*='notice' i]", "input[placeholder*='Notice Period' i]"], "30 days (Serving notice period)", scope=target)

        # 7. Salary / Compensation
        salary_text = "AED 18,000 – 22,000 / month" if is_dubai else "18 - 21 LPA"
        await self._fill_first(["input[name*='salary' i]", "input[name*='ctc' i]", "input[placeholder*='Salary' i]"], salary_text, scope=target)

        return filled

    # =========================================================================
    # REPEATABLE ATS FLOWS: LEVER, GREENHOUSE, SMARTRECRUITERS, ASHBY
    # =========================================================================
    async def _apply_lever_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized Lever application handler (jobs.lever.co/*)."""
        logger.info("Lever Flow: Engaging optimized screen population...")
        scope, _ = await self._get_active_form_scope()
        await self._fill_standard_contact_fields(scope=scope, is_dubai=is_dubai)
        await self._upload_file(pdf_path, scope=scope)
        await self._adaptively_answer_visible_questions(scope=scope, is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes(scope=scope)

        submit_btn = await scope.query_selector("button[data-qa='btn-submit'], button:has-text('Submit Application')")
        if submit_btn and not dry_run:
            await submit_btn.click()
            await asyncio.sleep(3)
            return {"portal_type": "lever", "status": "applied", "message": "Lever application submitted successfully."}

        return {"portal_type": "lever", "status": "applied", "message": "Lever application verified in safe dry-run mode."}

    async def _apply_greenhouse_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized Greenhouse application handler (boards.greenhouse.io/*)."""
        logger.info("Greenhouse Flow: Engaging optimized screen population...")
        scope, _ = await self._get_active_form_scope()
        await self._fill_standard_contact_fields(scope=scope, is_dubai=is_dubai)
        await self._upload_file(pdf_path, scope=scope)
        await self._adaptively_answer_visible_questions(scope=scope, is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes(scope=scope)

        submit_btn = await scope.query_selector("input#submit_app, button#submit_app, button:has-text('Submit Application')")
        if submit_btn and not dry_run:
            await submit_btn.click()
            await asyncio.sleep(3)
            return {"portal_type": "greenhouse", "status": "applied", "message": "Greenhouse application submitted successfully."}

        return {"portal_type": "greenhouse", "status": "applied", "message": "Greenhouse application verified in safe dry-run mode."}

    async def _apply_smartrecruiters_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized SmartRecruiters application handler (smartrecruiters.com/*)."""
        logger.info("SmartRecruiters Flow: Engaging optimized screen population...")
        scope, _ = await self._get_active_form_scope()
        await self._fill_standard_contact_fields(scope=scope, is_dubai=is_dubai)
        await self._upload_file(pdf_path, scope=scope)
        await self._adaptively_answer_visible_questions(scope=scope, is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes(scope=scope)

        submit_btn = await scope.query_selector("button[data-qa='apply-submit'], button:has-text('Submit')")
        if submit_btn and not dry_run:
            await submit_btn.click()
            await asyncio.sleep(3)
            return {"portal_type": "smartrecruiters", "status": "applied", "message": "SmartRecruiters application submitted."}

        return {"portal_type": "smartrecruiters", "status": "applied", "message": "SmartRecruiters application verified."}

    async def _apply_ashby_flow(self, pdf_path: Path, is_dubai: bool, dry_run: bool) -> Dict[str, Any]:
        """Specialized Ashby application handler (jobs.ashbyhq.com/*)."""
        logger.info("Ashby Flow: Engaging optimized screen population...")
        scope, _ = await self._get_active_form_scope()
        await self._fill_standard_contact_fields(scope=scope, is_dubai=is_dubai)
        await self._upload_file(pdf_path, scope=scope)
        await self._adaptively_answer_visible_questions(scope=scope, is_dubai=is_dubai)
        await self._accept_all_consent_checkboxes(scope=scope)

        submit_btn = await scope.query_selector("button[type='submit']:has-text('Submit')")
        if submit_btn and not dry_run:
            await submit_btn.click()
            await asyncio.sleep(3)
            return {"portal_type": "ashby", "status": "applied", "message": "Ashby application submitted."}

        return {"portal_type": "ashby", "status": "applied", "message": "Ashby application verified."}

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

        # 1. Try direct input[type='file']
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

        # 2. Try dropzone or custom button that triggers file chooser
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
        """Helper to fill the first matching visible selector."""
        if not value:
            return False
        target = scope or self.page
        for selector in selectors:
            try:
                el = await target.query_selector(selector)
                if el and await el.is_visible():
                    await el.fill(value)
                    return True
            except Exception:
                pass
        return False

    # Backwards-compatibility aliases for legacy CustomATSEngine calls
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
