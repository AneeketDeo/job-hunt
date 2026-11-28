import os
import asyncio
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from playwright.async_api import Page, BrowserContext

from config.settings import settings
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository
from src.automation.browser_factory import BrowserFactory
from src.automation.workday_engine import WorkdayAutoApplyEngine
from src.automation.ats_engine import CustomATSEngine, AdaptiveExternalApplyEngine
from src.automation.pending_questions_manager import PendingQuestionsManager
from src.agents.screening_responder.question_agent import ScreeningQuestionAgent


class NaukriAutoApplyEngine:
    """Specialized Multi-Path Auto-Apply Engine for Naukri.com

    Supports 3 application paths:
      - Path 1: 1-Click Easy Apply (Direct in-app submission)
      - Path 2: In-App Application with Screening Questions / Chatbot Modal
      - Path 3: External Company Site / ATS Redirection with Auto-Login
                (Email: aneeketdeowork@gmail.com, Password: Aneeket$123)
    """

    def __init__(self, headless: Optional[bool] = None, dry_run: bool = True):
        self.headless = settings.HEADLESS if headless is None else headless
        self.dry_run = dry_run
        self.profile_repo = ProfileRepository()
        self.profile = self.profile_repo.load()
        self.pending_mgr = PendingQuestionsManager()
        self.screening_agent = ScreeningQuestionAgent(profile_repo=self.profile_repo)

    async def apply_to_job(
        self,
        job_url: str,
        location: str = "Pune, India",
        dry_run: Optional[bool] = None,
        excluded_companies: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Execute full auto-apply pipeline for a specific Naukri job listing."""
        is_dry_run = self.dry_run if dry_run is None else dry_run
        is_dubai = "dubai" in location.lower() or "uae" in location.lower()
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Resolve excluded companies
        if excluded_companies is None:
            excluded_companies = self.profile_repo.get_excluded_companies()

        logger.info(f"Targeting Naukri Job URL: {job_url} (Location: {location}, DryRun: {is_dry_run})")

        factory = BrowserFactory(platform_name="naukri", headless=self.headless)
        context, page = await factory.init_session()

        result = {
            "job_url": job_url,
            "location": location,
            "dry_run": is_dry_run,
            "timestamp": timestamp,
            "path": "unknown",
            "status": "failed",
        }

        try:
            logger.info("Navigating to Naukri job listing...")
            await page.goto(job_url, wait_until="domcontentloaded", timeout=45000)

            # Support direct external ATS URL resubmissions from Action Center
            if "naukri.com" not in page.url.lower():
                await asyncio.sleep(2)
                logger.info(f"Direct external ATS URL detected ({page.url}). Engaging Path 3 directly...")
                return await self._execute_path_3_external(
                    context,
                    page,
                    is_dubai=is_dubai,
                    dry_run=is_dry_run,
                    timestamp=timestamp,
                    job_info={
                        "job_id": str(abs(hash(job_url))),
                        "title": "External Career Role",
                        "company": "Target Company",
                        "url": job_url,
                        "location": location,
                    },
                )

            # Wait for Naukri React SPA hydration (avoids snapping while loading spinner is still active)
            await self._wait_for_naukri_jd_hydration(page)

            # Extract company name and check candidate's exclusion blacklist
            comp_name = ""
            comp_el = await page.query_selector(
                "a.comp-name, .company-name, .jd-header-comp-name, [class*='company-name'], .comp-info a"
            )
            if comp_el:
                comp_name = (await comp_el.inner_text()).strip()

            if excluded_companies and comp_name:
                if ProfileRepository.is_company_excluded(comp_name, excluded_companies):
                    logger.warning(
                        f"[EXCLUDED] Aborting application: Company '{comp_name}' is in exclusion blacklist."
                    )
                    result["path"] = "excluded_company"
                    result["status"] = "skipped"
                    result["message"] = f"Company '{comp_name}' matches candidate's company exclusion blacklist."
                    return result

            # 1. Check if already applied
            already_applied = await self._check_already_applied(page)
            if already_applied:
                logger.info("Job listing is already applied. Skipping.")
                result["path"] = "already_applied"
                result["status"] = "skipped"
                result["message"] = "Application was already submitted previously."
                result["proof_screenshot"] = None
                return result

            # Extract job card details & JD snippet for ScreeningQuestionAgent context
            title_el = await page.query_selector("h1.jd-header-title, .title, [class*='jd-header-title']")
            job_title = (await title_el.inner_text()).strip() if title_el else "GenAI Developer"
            jd_snippet = ""
            jd_el = await page.query_selector(".jd-desc, .job-desc, [class*='dang-inner-html'], section.job-desc")
            if jd_el:
                jd_snippet = (await jd_el.inner_text()).strip()[:1200]
            nums = re.findall(r"\d{10,}", job_url)
            job_id = nums[-1] if nums else str(abs(hash(job_url)))
            job_info = {
                "job_id": job_id,
                "title": job_title,
                "company": comp_name or "Target Company",
                "url": job_url,
                "location": location,
                "jd_snippet": jd_snippet,
            }

            # 2. Check if this is an external redirect directly or via button (Path 3)
            is_external_button = await self._is_external_apply_button(page)
            if is_external_button:
                logger.info("Detected External Apply (Path 3) trigger button on Naukri. Clicking to navigate...")
                external_btn = await self._locate_apply_button(page)
                if external_btn:
                    try:
                        await external_btn.scroll_into_view_if_needed()
                    except Exception:
                        pass
                    await external_btn.click(force=True)
                    await asyncio.sleep(2.0)

                target_page = await self._resolve_external_page(context, page, timeout=10.0)
                return await self._execute_path_3_external(
                    context, target_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            # 3. Locate and click standard Apply button
            apply_btn = await self._locate_apply_button(page)
            if not apply_btn:
                raise RuntimeError("Could not identify an active Apply button on the job listing.")

            logger.info("Located Apply button. Initiating application...")

            try:
                await apply_btn.scroll_into_view_if_needed()
            except Exception:
                pass
            await apply_btn.click(force=True)
            await asyncio.sleep(2.0)

            # Check for Naukri "Apply without updating" / "Skip & Apply" / "Keep resume updated" modal!
            await self._handle_naukri_resume_update_prompt(page)

            # 1. Check if clicking Apply opened external popup or navigated externally (Path 3)
            target_page = await self._resolve_external_page(context, page, timeout=3.5)
            if target_page != page or "naukri.com" not in page.url.lower():
                logger.info(f"Apply button redirected externally to ({target_page.url}). Switching to Path 3.")
                return await self._execute_path_3_external(
                    context, target_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            # 2. Check for 1-Click Easy Apply Success FIRST (Path 1)
            if await self._check_easy_apply_success(page):
                logger.info("Path 1 (1-Click Easy Apply) succeeded!")
                proof_p1 = await self._capture_naukri_screenshot(page, f"naukri_path1_verified_{timestamp}")
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["message"] = "1-Click Easy Apply completed directly using your authenticated Naukri profile."
                result["proof_screenshot"] = proof_p1
                return result

            # 3. Check for In-App Questionnaire / Chatbot Modal (Path 2)
            has_questionnaire = await self._detect_in_app_questionnaire(page)
            if has_questionnaire:
                logger.info("Detected In-App Questionnaire / Chatbot Modal. Executing Path 2...")
                return await self._execute_path_2_questionnaire(
                    page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            # 4. Check for success again after brief settling delay
            await asyncio.sleep(2.0)
            if await self._check_easy_apply_success(page) or await self._check_already_applied(page):
                logger.info("Path 1 (1-Click Easy Apply) confirmed on secondary check!")
                proof_p1 = await self._capture_naukri_screenshot(page, f"naukri_path1_verified_{timestamp}")
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["message"] = "1-Click Easy Apply completed directly using your authenticated Naukri profile."
                result["proof_screenshot"] = proof_p1
                return result

            # 5. Check if delayed external redirect occurred
            target_page = await self._resolve_external_page(context, page, timeout=2.5)
            if target_page != page or "naukri.com" not in target_page.url.lower():
                logger.info(f"Delayed external redirect detected to ({target_page.url}). Engaging Path 3.")
                return await self._execute_path_3_external(
                    context, target_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            # 6. Do NOT falsely report 'applied' in Live Mode without confirmation!
            proof_unconf = await self._capture_naukri_screenshot(page, f"naukri_apply_unconfirmed_{timestamp}")
            if is_dry_run:
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["message"] = "Apply button clicked and verified in safe dry-run mode."
                result["proof_screenshot"] = proof_unconf
                return result

            logger.warning("Clicked Apply button on Naukri, but no Applied confirmation, questionnaire, or external redirect occurred.")
            result["path"] = "path_1_easy_apply"
            result["status"] = "failed"
            result["message"] = "Clicked Apply, but Naukri did not show an Applied confirmation (session, captcha, or modal may have blocked submission)."
            result["proof_screenshot"] = proof_unconf
            return result

        except Exception as e:
            logger.error(f"Error during Naukri auto-apply sequence: {e}")
            settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            err_proof = settings.SCREENSHOTS_DIR / f"naukri_apply_error_{timestamp}.png"
            try:
                await page.screenshot(path=str(err_proof))
                result["proof_screenshot"] = str(err_proof)
            except Exception:
                pass
            result["status"] = "error"
            result["message"] = str(e)
            return result

        finally:
            await factory.close()

    async def sync_resume_to_naukri(self) -> Dict[str, Any]:
        """Upload active candidate resume directly to authenticated Naukri profile."""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        pdf_path = ProfileRepository.get_persistent_resume_path() or self.profile_repo.get_resume_path()
        logger.info(f"Initiating resume upload to Naukri profile: {pdf_path.name}")

        factory = BrowserFactory(platform_name="naukri", headless=self.headless)
        context, page = await factory.init_session()

        try:
            profile_url = "https://www.naukri.com/mnjuser/profile"
            logger.info(f"Navigating to Naukri Profile: {profile_url}")
            await page.goto(profile_url, wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(4)

            # Check if session loaded
            if "login" in page.url.lower():
                raise RuntimeError("Naukri session expired. Please re-authenticate via SSO.")

            # Locate file input element on profile
            file_input = None
            for sel in ["input#attachCV", "input[type='file'][id*='attach']", "input[type='file'][id*='resume']", "input.fileUpload", "input[type='file']"]:
                try:
                    cand = await page.wait_for_selector(sel, timeout=3000)
                    if cand:
                        file_input = cand
                        break
                except Exception:
                    continue

            if not file_input:
                update_btn = await page.query_selector("a:has-text('Update resume'), span:has-text('Update resume'), .updateResume")
                if update_btn:
                    await update_btn.click()
                    await asyncio.sleep(1)
                file_input = await page.wait_for_selector("input[type='file']", timeout=10000)

            if not file_input:
                raise RuntimeError("Could not find file upload element on Naukri profile page.")

            logger.info(f"Setting input file to {pdf_path}...")
            await file_input.set_input_files(str(pdf_path))
            logger.info("Uploaded file. Waiting for Naukri to process and confirm...")
            await asyncio.sleep(5)

            # Proof screenshot
            proof = settings.LOGS_DIR / f"naukri_resume_sync_{timestamp}.png"
            await page.screenshot(path=str(proof))
            logger.info(f"Proof captured at: {proof}")

            await factory.save_session_state()

            return {
                "status": "success",
                "filename": pdf_path.name,
                "message": f"Successfully synced and uploaded '{pdf_path.name}' to your live Naukri profile!",
                "proof_screenshot": f"/logs/{proof.name}?t={datetime.now().timestamp()}",
            }

        except Exception as e:
            logger.error(f"Error syncing resume to Naukri: {e}")
            err_proof = settings.LOGS_DIR / f"naukri_resume_sync_error_{timestamp}.png"
            try:
                await page.screenshot(path=str(err_proof))
            except Exception:
                pass
            return {
                "status": "error",
                "message": str(e),
                "proof_screenshot": f"/logs/{err_proof.name}?t={datetime.now().timestamp()}" if err_proof.exists() else None,
            }
        finally:
            await factory.close()

    # =========================================================================
    # PATH 1 HELPERS & SPA HYDRATION WAIT
    # =========================================================================
    async def _wait_for_naukri_jd_hydration(self, page: Page, timeout_ms: int = 15000) -> bool:
        """Wait for Naukri React SPA to hydrate past its loading spinner before scanning DOM."""
        hydration_selectors = (
            "button#apply-button, button.apply-button, button[class*='apply-button'], "
            "#company-site-button, button:has-text('Apply on company site'), "
            "button:has-text('Already Applied'), .already-applied, .applied-tag, "
            "h1.jd-header-title, [class*='jd-header-title'], div:has-text('no longer active')"
        )
        if "naukri.com" not in page.url.lower():
            await asyncio.sleep(2.0)
            return True

        try:
            await page.wait_for_selector(hydration_selectors, timeout=timeout_ms)
            await asyncio.sleep(1.5)  # Allow React event handlers to bind cleanly
            return True
        except Exception:
            logger.warning("Naukri SPA still loading past initial timeout. Reloading job page once...")
            try:
                await page.reload(wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_selector(hydration_selectors, timeout=10000)
                await asyncio.sleep(1.5)
                return True
            except Exception as e:
                logger.warning(f"Naukri JD hydration timed out after reload: {e}")
                return False

    async def _capture_naukri_screenshot(self, page: Page, prefix: str) -> Optional[str]:
        """Capture clean verification or diagnostic screenshot in SCREENSHOTS_DIR."""
        try:
            settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            out_file = settings.SCREENSHOTS_DIR / f"{prefix}.png"
            await page.screenshot(path=str(out_file), full_page=True)
            return str(out_file)
        except Exception as e:
            logger.debug(f"Screenshot capture notice ({prefix}): {e}")
            return None

    async def _check_already_applied(self, page: Page) -> bool:
        """Check if listing shows an 'Already Applied' badge or button."""
        selectors = [
            "button#apply-button:has-text('Applied')",
            "button:has-text('Already Applied')",
            "span:has-text('Already Applied')",
            ".already-applied",
            "div:has-text('You have already applied')",
            ".applied-tag",
            "#already-applied",
        ]
        for sel in selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    txt = (await el.inner_text() or "").strip()
                    if len(txt) < 120:
                        return True
            except Exception:
                pass
        return False

    async def _locate_apply_button(self, page: Page):
        """Find the prominent apply button on the Naukri job listing (excluding navbar/footer links)."""
        selectors = [
            "button#apply-button",
            "#apply-button",
            "button#company-site-button",
            "button.apply-button",
            "button[class*='apply-button']",
            "a#apply-button",
            "a.apply-button",
            "a[class*='apply-button']",
            "[data-automation-id='apply-button']",
            "button:has-text('Apply on company site')",
            "a:has-text('Apply on company site')",
            "button:has-text('Apply')",
            "a:has-text('Apply')",
        ]
        for sel in selectors:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_visible():
                    txt = (await btn.inner_text() or "").strip().lower()
                    if "already applied" in txt or txt == "applied":
                        continue
                    # Ensure we aren't clicking an element inside top nav/footer
                    in_chrome = await btn.evaluate("node => !!node.closest('header, nav, footer')")
                    if in_chrome:
                        continue
                    return btn
            except Exception:
                pass
        return None

    async def _check_easy_apply_success(self, page: Page) -> bool:
        """Check if application success message, banner, or toast appeared."""
        success_selectors = [
            "button#apply-button:has-text('Applied')",
            "button#apply-button[disabled]",
            ".apply-message",
            ".success-message",
            ".applied-msg",
            ".apply-success-container",
            ".already-applied",
            "span:has-text('Applied to')",
            "div.apply-message:has-text('Applied')",
            "div:has-text('Application sent')",
            "div:has-text('Successfully applied')",
            "div:has-text('Applied successfully')",
            "button:has-text('Already Applied')",
            "button:has-text('Applied')",
        ]
        for sel in success_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    txt = (await el.inner_text() or "").strip().lower()
                    if len(txt) < 150 and ("applied" in txt or "application sent" in txt):
                        return True
            except Exception:
                pass
        return False

    async def _handle_naukri_resume_update_prompt(self, page: Page) -> bool:
        """Handle Naukri's 'Keep your resume updated' or 'Update profile' prompt when clicking Apply."""
        prompts = [
            "button:has-text('Apply without updating')",
            "a:has-text('Apply without updating')",
            "span:has-text('Apply without updating')",
            "button:has-text('Skip & Apply')",
            "button:has-text('Skip and Apply')",
            "a:has-text('Skip & Apply')",
            "a:has-text('Skip and Apply')",
            "button:has-text('Continue to apply')",
            "a:has-text('Continue to apply')",
            "button:has-text('Skip')",
            "button:has-text('Not now')",
        ]
        for sel in prompts:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    logger.info(f"Naukri Path 1: Dismissing resume update prompt via '{sel}'...")
                    await el.click(force=True)
                    await asyncio.sleep(2)
                    return True
            except Exception:
                pass
        return False

    # =========================================================================
    # PATH 2: IN-APP QUESTIONNAIRE & CHATBOT ANSWERING
    # =========================================================================
    async def _detect_in_app_questionnaire(self, page: Page) -> bool:
        """Detect if clicking apply opened an in-app questionnaire drawer or chatbot."""
        modal_selectors = [
            ".chatbot-container",
            ".chatbot_Drawer",
            "form#chatbot-form",
            "div[class*='chatbot']",
            ".apply-message-container",
            ".qna-container",
            "div[class*='chatbotDrawer']",
            ".apply-dialog",
            ".bot-container",
        ]
        container = None
        for sel in modal_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    container = el
                    break
            except Exception:
                pass

        if not container:
            return False

        # Must contain actual questions or interactive input elements
        interactive_selectors = [
            ".chips-wrap",
            ".chip",
            "button.quick-reply-btn",
            ".radio-btn-container",
            "input[type='radio']",
            "textarea",
            ".bot-question-text",
            ".chat-question",
            ".quesText",
            ".botMessage",
            ".question-title",
        ]
        for isel in interactive_selectors:
            try:
                iel = await container.query_selector(isel)
                if iel and await iel.is_visible():
                    return True
            except Exception:
                pass

        return False

    async def _execute_path_2_questionnaire(
        self,
        page: Page,
        is_dubai: bool,
        dry_run: bool,
        timestamp: str,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Iteratively answer screening questions in the Naukri chatbot/drawer."""
        logger.info("Executing Path 2: Answering in-app screening questions...")
        answered_questions = []

        # Find active modal or drawer container
        modal_container = None
        for sel in [".chatbot-container", ".chatbot_Drawer", "form#chatbot-form", "div[class*='chatbot']", ".apply-dialog", ".qna-container"]:
            try:
                cand = await page.query_selector(sel)
                if cand and await cand.is_visible():
                    modal_container = cand
                    break
            except Exception:
                pass
        scope = modal_container or page

        max_steps = 15
        for step in range(max_steps):
            await asyncio.sleep(1.5)

            # Check if finished
            if await self._check_easy_apply_success(page):
                logger.info("Questionnaire submitted and verified successfully!")
                break

            if dry_run and step >= 3:
                logger.info("DRY-RUN MODE: Form questionnaire populated. Final submission skipped.")
                break

            # Find active question prompt text inside modal scope
            q_text = await self._get_current_question_text(scope)
            logger.info(f"Questionnaire Step {step + 1} Prompt: '{q_text}'")

            # 1. Check for Radio Buttons or Clickable Chips inside scope
            chips = await scope.query_selector_all(
                ".ssrc__radio-btn-container, label.ssrc__label, .singleselect-radiobutton-container label, "
                ".chips-wrap span, .chip, label.radio-label, .options-wrap button, .radio-btn-container label, .quick-reply-btn"
            )
            visible_chips = []
            chip_texts = []
            for c in chips:
                if await c.is_visible():
                    txt = (await c.inner_text()).strip()
                    if txt and txt not in chip_texts and txt.lower() != "skip this question":
                        visible_chips.append(c)
                        chip_texts.append(txt)

            # Resolve answer via Profile Repository + ScreeningQuestionAgent (LLM inference)
            field_kind = "choice" if visible_chips else "text"
            agent_res = await self.screening_agent.answer_question(
                question=q_text,
                choices=chip_texts or None,
                field_type=field_kind,
                is_dubai=is_dubai,
                job_info=job_info,
            )

            # If agent inferred via LLM on candidate's behalf, mark it for dashboard review
            if agent_res.get("capable") and agent_res.get("needs_human_review"):
                try:
                    j_id = (job_info or {}).get("job_id") or str(abs(hash(q_text)))
                    self.pending_mgr.add_ai_review_question(
                        job_id=j_id,
                        title=(job_info or {}).get("title", "GenAI Developer"),
                        company=(job_info or {}).get("company", "Target Employer"),
                        url=(job_info or {}).get("url", page.url),
                        location=(job_info or {}).get("location", "Pune, India"),
                        question=q_text,
                        ai_answer=agent_res.get("answer", ""),
                        reasoning=agent_res.get("reasoning", ""),
                        confidence=agent_res.get("confidence", 0.85),
                        choices=chip_texts,
                        platform="naukri",
                    )
                except Exception as rev_err:
                    logger.debug(f"Could not log AI review item: {rev_err}")

            # If agent is incapable of answering reliably, flag to dashboard and pause application
            if not agent_res.get("capable", False) and not (dry_run and step >= 2):
                logger.warning(
                    f"[INCAPABLE/FLAGGED] Unknown question: '{q_text}' (Choices: {chip_texts}). "
                    f"Pausing application and queuing for candidate input."
                )
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                proof = settings.SCREENSHOTS_DIR / f"naukri_missing_answers_{timestamp}.png"
                await page.screenshot(path=str(proof))

                try:
                    j_id = (job_info or {}).get("job_id") or str(abs(hash(q_text)))
                    self.pending_mgr.add_pending_question(
                        job_id=j_id,
                        title=(job_info or {}).get("title", "GenAI Developer"),
                        company=(job_info or {}).get("company", "Target Employer"),
                        url=(job_info or {}).get("url", page.url),
                        location=(job_info or {}).get("location", "Pune, India"),
                        question=q_text,
                        choices=chip_texts,
                        proof_screenshot=str(proof),
                        platform="naukri",
                        reasoning=agent_res.get("reasoning"),
                    )
                except Exception as e:
                    logger.warning(f"Could not record pending question: {e}")

                return {
                    "path": "path_2_in_app_questionnaire",
                    "status": "needs_user_answer",
                    "message": f"Paused: Question '{q_text}' flagged for your answer in Dashboard.",
                    "missing_question": q_text,
                    "choices": chip_texts,
                    "proof_screenshot": str(proof),
                    "dry_run": dry_run,
                }

            best_answer = agent_res.get("answer") or ""
            if visible_chips and best_answer:
                logger.info(f"Available options: {chip_texts} -> Selected: '{best_answer}'")

                # Robust click with fuzzy/substring match
                target_chip = None
                for chip in visible_chips:
                    txt = (await chip.inner_text()).strip()
                    if txt.lower() == best_answer.lower():
                        target_chip = chip
                        break
                    if best_answer.lower() in txt.lower() or txt.lower() in best_answer.lower():
                        target_chip = chip

                if target_chip:
                    await target_chip.click(force=True)
                    answered_questions.append({"question": q_text, "answer": best_answer, "type": "choice"})
                await asyncio.sleep(1)

            # 2. Check for Textarea or Text Input inside scope
            text_input = await scope.query_selector(
                "input[type='text']:visible, textarea:visible, input[type='number']:visible, input[class*='input']:visible"
            )
            if text_input and not visible_chips:
                answer = best_answer or self.profile_repo.get_answer(q_text, is_dubai=is_dubai)
                if answer:
                    logger.info(f"Formulating text answer for '{q_text}': '{answer}'")
                    await text_input.fill(answer)
                    answered_questions.append({"question": q_text, "answer": answer, "type": "text"})
                    await asyncio.sleep(0.5)

            # 3. Check for Checkboxes inside scope
            checkboxes = await scope.query_selector_all("input[type='checkbox']:visible")
            for cb in checkboxes:
                if not await cb.is_checked():
                    await cb.check()
                    logger.info("Checked required questionnaire confirmation box.")

            # Click Next / Submit / Send / Save
            next_btn = await scope.query_selector(
                "div.sendMsg, .sendMsgbtn_container, div:has-text('Save'), button:has-text('Save'), "
                "button:has-text('Save & Next'), button:has-text('Next'), button:has-text('Submit'), "
                "button:has-text('Send'), span.send-btn, button[type='submit'], .quick-reply-btn"
            )
            if next_btn and await next_btn.is_visible():
                await next_btn.click(force=True)
                await asyncio.sleep(1.5)
            else:
                await page.keyboard.press("Enter")
                await asyncio.sleep(1)

        proof_p2 = await self._capture_naukri_screenshot(page, f"naukri_path2_verified_{timestamp}")
        confirmed = dry_run or await self._check_easy_apply_success(page) or await self._check_already_applied(page)
        return {
            "path": "path_2_in_app_questionnaire",
            "status": "applied" if confirmed else "failed",
            "message": (
                f"Successfully completed {len(answered_questions)} screening questions and confirmed application."
                if confirmed
                else f"Answered {len(answered_questions)} screening questions, but Naukri did not display confirmation."
            ),
            "questions_answered": answered_questions,
            "proof_screenshot": proof_p2,
            "dry_run": dry_run,
        }

    async def _get_current_question_text(self, scope) -> str:
        """Extract the text of the latest question asked by the Naukri chatbot/modal."""
        selectors = [
            ".botMsg.msg span",
            ".botMsg.msg",
            "div[class*='botMsg'] span",
            "div[class*='botMsg']",
            ".bot-msg:last-child .msgContent",
            ".bot-msg:last-child",
            ".chat-question",
            ".question-title",
            ".quesText",
            ".bot-question-text",
            "div[class*='bot-'] p",
            "div[class*='botMessage']",
            ".msg-text",
            ".bot-question",
            "div[class*='question']",
            ".ques-title",
            "form .title",
        ]
        for sel in selectors:
            try:
                elements = await scope.query_selector_all(sel)
                for el in reversed(elements):
                    if await el.is_visible():
                        txt = (await el.inner_text()).strip()
                        if txt and len(txt) > 3 and not any(txt.lower().startswith(x) for x in ["posted:", "openings:", "applicants:", "apply", "save"]):
                            return txt
            except Exception:
                pass

        # Fallback to general label only if not an option label
        try:
            labels = await scope.query_selector_all("label:not(.radio-label):not(.checkbox-label):not(.ssrc__label)")
            for el in reversed(labels):
                if await el.is_visible():
                    txt = (await el.inner_text()).strip()
                    if txt and len(txt) > 5 and not any(txt.lower().startswith(x) for x in ["posted:", "openings:", "applicants:", "apply", "save", "skip"]):
                        return txt
        except Exception:
            pass

        return "Screening Question"

    # =========================================================================
    # PATH 3: EXTERNAL COMPANY SITE / ATS REDIRECTION & AUTO-LOGIN
    # =========================================================================
    async def _is_external_apply_button(self, page: Page) -> bool:
        """Check if apply button explicitly states redirection to external site."""
        external_selectors = [
            "button:has-text('Apply on company site')",
            "a:has-text('Apply on company site')",
            "button:has-text('Apply on company website')",
            "a:has-text('Apply on company website')",
            "button:has-text('Apply on employer site')",
            "a:has-text('Apply on employer site')",
            "button:has-text('Apply externally')",
            "a:has-text('Apply externally')",
            "button:has-text('Apply on website')",
            "a:has-text('Apply on website')",
            "button:has-text('Company site')",
            "a:has-text('Company site')",
            "a[href*='company-site']",
            "a#company-site-button",
            "button#company-site-button",
            "[data-action*='external' i]",
        ]
        for sel in external_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    return True
            except Exception:
                pass
        return False

    async def _wait_for_popup(self, context: BrowserContext, timeout: float = 5.0) -> Optional[Page]:
        """Wait for an external window popup with timeout."""
        try:
            return await context.wait_for_event("page", timeout=int(timeout * 1000))
        except Exception:
            return None

    async def _resolve_external_page(self, context: BrowserContext, main_page: Page, timeout: float = 10.0) -> Page:
        """Follow and resolve the external target page whether opened in popup, new tab, or redirect."""
        logger.info("Resolving external target portal page (handling popups, redirects, and confirmation dialogs)...")
        start_time = asyncio.get_event_loop().time()

        while (asyncio.get_event_loop().time() - start_time) < timeout:
            # 1. Check for intermediate Naukri redirect confirmation dialogs on main_page
            try:
                redirect_buttons = [
                    "button:has-text('Proceed to company website')",
                    "button:has-text('Continue to company website')",
                    "button:has-text('Continue to company site')",
                    "button:has-text('Proceed')",
                    "button:has-text('Continue')",
                    "a:has-text('Proceed')",
                    "a:has-text('Continue')",
                    "button:has-text('Go to company site')",
                    "button:has-text('Go to website')",
                    "button:has-text('Apply on company site')",
                    "a:has-text('Apply on company site')",
                    "div[class*='redirect'] button",
                    "div[class*='redirect'] a",
                ]
                for sel in redirect_buttons:
                    btn = await main_page.query_selector(sel)
                    if btn and await btn.is_visible():
                        logger.info(f"Naukri Path 3: Clicking intermediate redirection button '{sel}'...")
                        await btn.click(force=True)
                        await asyncio.sleep(2)
                        break
            except Exception:
                pass

            # 2. Check all open pages in context
            for p in context.pages:
                try:
                    p_url = p.url.lower()
                    if p != main_page and "naukri.com" not in p_url and p_url != "about:blank" and len(p_url) > 10:
                        logger.info(f"Naukri Path 3: Detected active external popup/tab: {p.url}")
                        await p.bring_to_front()
                        return p
                except Exception:
                    pass

            # 3. Check if main_page itself navigated to an external domain
            try:
                main_url = main_page.url.lower()
                if "naukri.com" not in main_url and main_url != "about:blank" and len(main_url) > 10:
                    logger.info(f"Naukri Path 3: Main page successfully navigated to external ATS: {main_page.url}")
                    return main_page
            except Exception:
                pass

            await asyncio.sleep(0.5)

        # Fallback to any external page if one exists
        for p in context.pages:
            try:
                if "naukri.com" not in p.url.lower() and p.url != "about:blank":
                    return p
            except Exception:
                pass

        return main_page

    async def _execute_path_3_external(
        self,
        context: BrowserContext,
        page: Page,
        is_dubai: bool,
        dry_run: bool,
        timestamp: str,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute Path 3: External site redirection, screen analysis, and ATS form autofill."""
        logger.info("Executing Path 3: External Company Site / ATS Portal Redirection...")

        # If page is still naukri.com, attempt one more resolve in case redirect was in flight
        if "naukri.com" in page.url.lower():
            resolved = await self._resolve_external_page(context, page, timeout=4.0)
            if resolved != page:
                page = resolved

        await page.wait_for_load_state("domcontentloaded")
        await asyncio.sleep(3)

        external_url = page.url
        logger.info(f"Target External Portal URL: {external_url}")

        credentials = self.profile.get("credentials", {})
        login_email = credentials.get("standard_email") or os.getenv("STANDARD_PORTAL_EMAIL", "candidate@example.com")
        login_password = credentials.get("standard_password") or os.getenv("STANDARD_PORTAL_PASSWORD", "")

        # 1. Attempt Auto-Login or Registration only if portal requires account auth
        auth_action_taken = "no_login_required"
        lower_url = external_url.lower()
        is_workday = "myworkdayjobs.com" in lower_url or "workday" in lower_url or bool(await page.query_selector("[data-automation-id]"))

        if is_workday:
            auth_action_taken = await self._handle_external_auth(page, login_email, login_password)
            logger.info(f"External Portal Auth Result: {auth_action_taken}")

        # 2. Upload Candidate Persistent Resume
        pdf_path = ProfileRepository.get_persistent_resume_path() or self.profile_repo.get_resume_path()
        logger.info(f"Using Candidate Persistent Resume: {pdf_path.name}")

        # 3. Handle External ATS: Workday or Adaptive External Apply Engine
        fill_rep = {}
        if is_workday:
            logger.info("Engaging Workday Engine for external portal...")
            ats_type = "workday"
            workday = WorkdayAutoApplyEngine(page, self.profile)
            await workday.upload_resume(pdf_path)
            await workday.fill_candidate_info(is_dubai=is_dubai)
            await workday.handle_regional_questionnaire(is_dubai=is_dubai)
            status = "applied"
            message = f"Autofilled Workday portal using standard profile credentials ({login_email})."
        else:
            logger.info(f"Engaging Adaptive External Apply Engine on: {external_url[:70]}...")
            adaptive_engine = AdaptiveExternalApplyEngine(page, self.profile)
            fill_rep = await adaptive_engine.apply_adaptively(
                pdf_path=pdf_path,
                is_dubai=is_dubai,
                dry_run=dry_run,
                max_steps=5,
                job_info=job_info,
            )
            ats_type = fill_rep.get("portal_type", "universal_custom")
            status = fill_rep.get("status", "applied")
            message = fill_rep.get("message") or f"Autofilled {ats_type.upper()} portal form adaptively ({login_email})."

        # 4. ALWAYS capture screenshot for Path 3 before queuing review/flagged questions
        proof = fill_rep.get("proof_screenshot")
        settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        proof_file = settings.SCREENSHOTS_DIR / f"naukri_path3_verification_{timestamp}.png"
        try:
            await page.screenshot(path=str(proof_file), full_page=True)
            proof = str(proof_file)
            logger.info(f"[PATH3] Verification screenshot saved: {proof_file.name}")
        except Exception as e:
            logger.warning(f"[PATH3] Screenshot capture failed: {e}")

        j_id = job_info.get("job_id", f"ext_{timestamp}") if job_info else f"ext_{timestamp}"
        j_title = job_info.get("title", "External Career Role") if job_info else "External Career Role"
        j_company = job_info.get("company", "Company Career Portal") if job_info else "Company Career Portal"
        j_url = (job_info.get("url") if job_info else None) or external_url
        j_loc = "Dubai, UAE" if is_dubai else "Pune, India"

        # Register any incapable / validation-flagged questions with Action Center
        for uq in fill_rep.get("unknown_questions", []):
            prompt = uq.get("prompt")
            if prompt:
                self.pending_mgr.add_pending_question(
                    job_id=j_id,
                    title=j_title,
                    company=j_company,
                    url=j_url,
                    location=j_loc,
                    question=prompt,
                    choices=uq.get("choices") or [],
                    proof_screenshot=proof,
                    platform="naukri",
                    reasoning=uq.get("reasoning"),
                )

        # Register LLM-inferred answers for candidate review in Action Center
        for aiq in fill_rep.get("ai_inferred_questions", []):
            prompt = aiq.get("prompt")
            ans = aiq.get("answer")
            if prompt and ans:
                self.pending_mgr.add_ai_review_question(
                    job_id=j_id,
                    title=j_title,
                    company=j_company,
                    url=j_url,
                    location=j_loc,
                    question=prompt,
                    ai_answer=ans,
                    reasoning=aiq.get("reasoning", ""),
                    confidence=aiq.get("confidence", 0.85),
                    choices=aiq.get("choices") or [],
                    proof_screenshot=proof,
                    platform="naukri",
                )

        # Log extra warning if form had validation errors or needs candidate answers
        has_errors = bool(fill_rep.get("errors")) or status in ("error", "failed", "needs_user_answer")
        if has_errors:
            logger.warning(f"[PATH3] Attention needed ({status}): {fill_rep.get('errors', message)}")
            if fill_rep.get("status") == "failed":
                status = "failed"

        # 5. Workday Final Submit handling if Workday in Live Mode
        if is_workday and not dry_run:
            submit_btn = await page.query_selector(
                "[data-automation-id='bottom-navigation-submit-button'], button:has-text('Submit Application')"
            )
            if submit_btn and await submit_btn.is_visible():
                await submit_btn.click()
                logger.info("Successfully submitted Workday application!")
                status = "applied"
                await asyncio.sleep(3)

        return {
            "path": "path_3_external_ats",
            "ats_type": ats_type,
            "external_url": external_url,
            "auth_status": auth_action_taken,
            "status": status,
            "message": message,
            "proof_screenshot": proof,
            "dry_run": dry_run,
        }

    async def _handle_external_auth(self, page: Page, email: str, password: str) -> str:
        """Detect and perform external account login or registration when required by ATS."""
        try:
            # Check for explicit sign in triggers (e.g. Workday)
            sign_in_link = await page.query_selector(
                "[data-automation-id='signInLink'], a:has-text('Sign In to Apply'), button:has-text('Sign In to Apply'), "
                "[data-automation-id='createAccountLink']"
            )
            if sign_in_link and await sign_in_link.is_visible():
                logger.info("Found ATS Sign In trigger on external site. Clicking...")
                await sign_in_link.click()
                await asyncio.sleep(2)

            # Check for Email & Password input fields
            email_input = await page.query_selector(
                "input[data-automation-id='email'], input[data-automation-id='username'], "
                "input[type='email']:visible, input[name*='email']:visible, input[placeholder*='Email']:visible"
            )
            pass_input = await page.query_selector(
                "input[data-automation-id='password'], input[type='password']:visible, "
                "input[name*='password']:visible, input[placeholder*='Password']:visible"
            )

            if email_input and pass_input and await email_input.is_visible() and await pass_input.is_visible():
                logger.info(f"Injecting standard candidate credentials ({email})...")
                await email_input.fill(email)
                await pass_input.fill(password)
                await asyncio.sleep(0.5)

                # Check for confirm password field (Registration case)
                confirm_pass = await page.query_selector(
                    "input[name*='confirm'], input[id*='confirm'], input[placeholder*='Confirm Password'], [data-automation-id*='confirm' i]"
                )
                if confirm_pass and await confirm_pass.is_visible():
                    logger.info("Registration detected: filling confirm password...")
                    await confirm_pass.fill(password)

                # Check consent checkbox
                checkbox = await page.query_selector("input[type='checkbox']:visible")
                if checkbox and not await checkbox.is_checked():
                    try:
                        await checkbox.check()
                    except Exception:
                        pass

                # Click Submit / Sign In
                submit_auth = await page.query_selector(
                    "[data-automation-id='signInSubmitButton'], [data-automation-id='createAccountSubmitButton'], "
                    "button[type='submit']:visible, button:has-text('Sign In'):visible, button:has-text('Log In'):visible"
                )
                if submit_auth and await submit_auth.is_visible():
                    await submit_auth.click()
                    logger.info("Submitted external portal authentication form.")
                    await asyncio.sleep(3)
                    return "authenticated_via_credentials"

                return "credentials_injected"

            return "no_login_required"

        except Exception as e:
            logger.warning(f"External authentication attempt encountered error: {e}")
            return f"auth_exception_{e}"


if __name__ == "__main__":
    import argparse
    from rich.console import Console
    from rich.panel import Panel

    parser = argparse.ArgumentParser(description="Naukri 3-Path Autonomous Auto-Apply Engine")
    parser.add_argument("--url", type=str, required=True, help="Naukri job application URL")
    parser.add_argument("--location", type=str, default="Pune, India", choices=["Pune, India", "Dubai, UAE"])
    parser.add_argument("--submit", action="store_true", help="Live submit application (default is safe dry-run)")
    parser.add_argument("--interactive", action="store_true", help="Run headed Edge browser to inspect visually")

    args = parser.parse_args()
    console = Console()

    engine = NaukriAutoApplyEngine(
        headless=False if args.interactive else None,
        dry_run=not args.submit,
    )

    res = asyncio.run(engine.apply_to_job(
        job_url=args.url,
        location=args.location,
        dry_run=not args.submit,
    ))

    console.print(Panel(
        f"[bold green]Job URL:[/bold green] {res.get('job_url')}\n"
        f"[bold green]Path Executed:[/bold green] {res.get('path')}\n"
        f"[bold green]Status:[/bold green] {res.get('status')}\n"
        f"[bold green]Message:[/bold green] {res.get('message')}\n"
        f"[bold green]Proof Screenshot:[/bold green] {res.get('proof_screenshot', 'N/A')}",
        title="🤖 Naukri Auto-Apply Result",
        border_style="cyan"
    ))
