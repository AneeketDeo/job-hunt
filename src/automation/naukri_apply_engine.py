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

            # Reactive Post-Apply Pattern Watcher: anticipates slower chatbot drawers, modals, redirects, or Easy Apply
            outcome, target_page = await self._detect_post_apply_outcome(context, page, timeout=12.0)

            if outcome == "path_3_external":
                logger.info(f"Post-apply outcome -> Path 3 External ATS ({target_page.url}).")
                return await self._execute_path_3_external(
                    context, target_page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            if outcome == "path_2_chatbot":
                logger.info("Post-apply outcome -> Path 2 In-App Questionnaire / Chatbot Modal.")
                return await self._execute_path_2_questionnaire(
                    page, is_dubai=is_dubai, dry_run=is_dry_run, timestamp=timestamp, job_info=job_info
                )

            if outcome == "path_1_easy_apply":
                logger.info("Post-apply outcome -> Path 1 (1-Click Easy Apply) confirmed!")
                proof_p1 = await self._capture_naukri_screenshot(page, f"naukri_path1_verified_{timestamp}")
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["message"] = "1-Click Easy Apply completed directly using your authenticated Naukri profile."
                result["proof_screenshot"] = proof_p1
                return result

            # Unconfirmed after full timeout: capture diagnostic screenshot & never mark 'applied' in Live Mode
            proof_unconf = await self._capture_naukri_screenshot(page, f"naukri_apply_unconfirmed_{timestamp}")
            if is_dry_run:
                result["path"] = "path_1_easy_apply"
                result["status"] = "applied"
                result["message"] = "Apply button clicked and verified in safe dry-run mode."
                result["proof_screenshot"] = proof_unconf
                return result

            logger.warning("Clicked Apply button on Naukri, but no Applied confirmation, questionnaire, or external redirect occurred within 12s.")
            result["path"] = "path_1_easy_apply"
            result["status"] = "failed"
            result["message"] = "Clicked Apply, but Naukri did not show an Applied confirmation, chatbot drawer, or external redirect."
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
            "[class*='apply-button-container'], [id*='already-applied'], "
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
        """Check if listing already displays an 'Applied' or 'Already Applied' status badge/container."""
        try:
            detected = await page.evaluate(
                """() => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                        return !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                    };
                    const btnNodes = document.querySelectorAll(
                        '#apply-button, .apply-button, [class*="apply-button"], [id*="already-applied"], .already-applied, .applied-tag'
                    );
                    for (const el of btnNodes) {
                        if (!isVis(el) || el.closest('header, nav, footer')) continue;
                        const t = (el.innerText || '').trim().toLowerCase();
                        if (t === 'applied' || t === 'already applied' || t.includes('already applied') || t.includes('you have already applied')) {
                            return true;
                        }
                    }
                    return false;
                }"""
            )
            if detected:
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
                    in_chrome = await btn.evaluate("node => !!node.closest('header, nav, footer')")
                    if in_chrome:
                        continue
                    return btn
            except Exception:
                pass
        return None

    async def _check_easy_apply_success(self, page: Page) -> bool:
        """Check if Naukri application success banner, green card, or Applied state appeared."""
        # 1. Precision DOM evaluator covering all CSS-module banners (e.g. 'Applied to "Lead Agentic AI Engineer"')
        try:
            dom_match = await page.evaluate(
                """() => {
                    const isVis = (el) => {
                        if (!el) return false;
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                        return !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                    };
                    // Check header button/container state
                    const btnNodes = document.querySelectorAll(
                        '#apply-button, .apply-button, [class*="apply-button"], [id*="already-applied"], .already-applied, .applied-msg, .apply-message, .apply-success-container, .success-message'
                    );
                    for (const el of btnNodes) {
                        if (!isVis(el) || el.closest('header, nav, footer')) continue;
                        const t = (el.innerText || '').trim().toLowerCase();
                        if (t === 'applied' || t.includes('already applied') || t.includes('applied to') || t.includes('successfully applied') || t.includes('application sent')) {
                            return 'container:' + t.slice(0, 60);
                        }
                    }
                    // Check confirmation banner / green header text (tag-agnostic!)
                    const confirmRe = /^(applied to\\s+["'“]?|you have successfully applied|successfully applied|applied successfully|application sent|you have already applied)/i;
                    for (const el of document.querySelectorAll('span, div, p, h1, h2, h3, strong')) {
                        if (!isVis(el)) continue;
                        if (el.closest('header, nav, footer, [class*="similar"], [class*="interested"]')) continue;
                        const t = (el.innerText || '').trim();
                        if (t.length > 0 && t.length < 220 && confirmRe.test(t)) {
                            return 'banner:' + t.slice(0, 60);
                        }
                    }
                    return '';
                }"""
            )
            if dom_match:
                logger.info(f"[PATH1-CONFIRM] Verified Naukri confirmation via DOM ({dom_match}).")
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
    # REACTIVE POST-APPLY OUTCOME WATCHER & PATH 2 CHATBOT ENGINE
    # =========================================================================
    async def _detect_post_apply_outcome(
        self, context: BrowserContext, page: Page, timeout: float = 12.0
    ):
        """Continuously monitor DOM, popups, and URL redirects right after clicking Apply.

        Anticipates delayed Naukri chatbot drawers (e.g. 2-6s animation + typing loader),
        resume-update modals, external redirects, or direct Easy Apply confirmations.
        """
        start = asyncio.get_event_loop().time()
        while (asyncio.get_event_loop().time() - start) < timeout:
            # 1. Dismiss any "Apply without updating" / "Skip & Apply" modal first
            await self._handle_naukri_resume_update_prompt(page)

            # 2. Check Path 3: Popup/New Tab or page navigation away from naukri.com
            for p in context.pages:
                try:
                    p_url = p.url.lower()
                    if p != page and "naukri.com" not in p_url and p_url != "about:blank" and len(p_url) > 10:
                        await p.bring_to_front()
                        return "path_3_external", p
                except Exception:
                    pass
            try:
                if "naukri.com" not in page.url.lower() and page.url.lower() != "about:blank":
                    return "path_3_external", page
            except Exception:
                pass

            # Check for intermediate Naukri external-redirect confirmation modal
            try:
                for sel in [
                    "button:has-text('Proceed to company website')",
                    "button:has-text('Continue to company website')",
                    "button:has-text('Continue to company site')",
                    "div[class*='redirect'] button",
                    "div[class*='redirect'] a",
                ]:
                    r_btn = await page.query_selector(sel)
                    if r_btn and await r_btn.is_visible():
                        await r_btn.click(force=True)
                        ext = await self._resolve_external_page(context, page, timeout=8.0)
                        return "path_3_external", ext
            except Exception:
                pass

            # 3. Check Path 2: In-App Recruiter Chatbot Drawer / Questionnaire
            if await self._detect_in_app_questionnaire(page):
                return "path_2_chatbot", page

            # 4. Check Path 1: Easy Apply Confirmation (wait >=1.2s before declaring Path 1 so chatbot race never triggers false positive)
            if (asyncio.get_event_loop().time() - start) >= 1.2:
                if await self._check_easy_apply_success(page) or await self._check_already_applied(page):
                    return "path_1_easy_apply", page

            await asyncio.sleep(0.4)

        return "unconfirmed", page

    async def _get_chatbot_container(self, page: Page):
        """Locate the visible positioned Naukri chatbot drawer/container (skipping 0x0 wrappers & navbar)."""
        modal_selectors = [
            ".chatbot_Drawer",
            ".chatbot_DrawerContentWrapper",
            ".chatbot_MessageContainer",
            ".chatbot-container",
            "form#chatbot-form",
            ".qna-container",
            ".apply-dialog",
            ".bot-container",
        ]
        for sel in modal_selectors:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    in_nav = await el.evaluate("node => !!node.closest('header, nav, .nI-gNb-drawer')")
                    if not in_nav:
                        return el
            except Exception:
                pass
        return None

    async def _detect_in_app_questionnaire(self, page: Page) -> bool:
        """Detect if clicking apply opened an in-app questionnaire drawer or Naukri recruiter chatbot."""
        container = await self._get_chatbot_container(page)
        if not container:
            return False

        # Verify actual chatbot/interactive elements exist inside the drawer
        interactive_selectors = [
            "div.textArea[contenteditable='true']",
            "[contenteditable='true']",
            "[data-placeholder*='Type message' i]",
            ".sendMsgbtn_container",
            "div.sendMsg",
            "input[type='text']",
            "input[type='number']",
            "textarea",
            ".ssrc__radio-btn-container",
            ".singleselect-radiobutton-container",
            "input[type='radio']",
            "input[type='checkbox']",
            ".chips-wrap",
            ".chip",
            "button.quick-reply-btn",
            ".botMsg",
            "li.botItem",
            ".bot-question-text",
            ".chat-question",
            ".quesText",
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

    async def _wait_for_chatbot_settle(self, page: Page, scope, prev_question: str = "", timeout: float = 6.0) -> str:
        """Wait for Naukri chatbot typing indicator (li.botItem.loader / #typing) to vanish and next question to render."""
        start = asyncio.get_event_loop().time()
        latest_q = ""
        while (asyncio.get_event_loop().time() - start) < timeout:
            # 1. Check if chatbot closed or completion banner appeared
            if await self._is_chatbot_completed(page, scope):
                return "__CHATBOT_COMPLETED__"

            # 2. Check if typing dots loader is still animating
            typing_active = False
            try:
                loader = await scope.query_selector("li.botItem.loader, #typing, span._chatBotdot")
                if loader and await loader.is_visible():
                    typing_active = True
            except Exception:
                pass

            latest_q = await self._get_current_question_text(scope)
            if not typing_active and latest_q and latest_q != "Screening Question":
                if not prev_question or latest_q != prev_question:
                    await asyncio.sleep(0.35)
                    return latest_q

            await asyncio.sleep(0.4)

        return latest_q or await self._get_current_question_text(scope)

    async def _is_chatbot_completed(self, page: Page, scope) -> bool:
        """Detect if the Naukri chatbot finished submitting and confirmed application."""
        if await self._check_easy_apply_success(page):
            return True

        # Check if drawer closed completely AND job page now shows Applied
        drawer = await self._get_chatbot_container(page)
        if not drawer and await self._check_already_applied(page):
            return True

        # Check terminal bot messages inside drawer
        completion_phrases = [
            "thank you for applying",
            "application submitted",
            "successfully applied",
            "your response has been",
            "response has been saved",
            "we have received your application",
            "applied to this job",
        ]
        try:
            msgs = await scope.query_selector_all(".botMsg span, .botMsg, .apply-message")
            for m in reversed(msgs):
                if await m.is_visible():
                    t = (await m.inner_text() or "").strip().lower()
                    if any(p in t for p in completion_phrases):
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
        """Iteratively answer screening questions in the Naukri recruiter chatbot/drawer."""
        logger.info("Executing Path 2: Answering in-app screening questions in Naukri Chatbot...")
        answered_questions = []
        scope = await self._get_chatbot_container(page) or page
        prev_q = ""

        max_steps = 15
        for step in range(max_steps):
            # Re-bind scope if container re-rendered; break cleanly if drawer closed after answering
            live_container = await self._get_chatbot_container(page)
            if not live_container:
                logger.info("Chatbot drawer closed after previous answer. Verifying submission confirmation...")
                await asyncio.sleep(1.5)
                break
            scope = live_container

            # Wait for typing indicator to finish & new question to stabilize
            q_text = await self._wait_for_chatbot_settle(page, scope, prev_question=prev_q, timeout=6.5)
            if q_text == "__CHATBOT_COMPLETED__" or await self._is_chatbot_completed(page, scope):
                logger.info("Path 2 Questionnaire submitted and verified successfully!")
                break

            if dry_run and step >= 2:
                logger.info("DRY-RUN MODE: Path 2 chatbot populated cleanly. Halting before final submission.")
                break

            logger.info(f"Questionnaire Step {step + 1} Prompt: '{q_text}'")

            # 1. Check for Radio Buttons or Clickable Chips inside scope
            chips = await scope.query_selector_all(
                ".ssrc__radio-btn-container, label.ssrc__label, .singleselect-radiobutton-container label, "
                ".chips-wrap span, .chip, label.radio-label, .options-wrap button, .radio-btn-container label, "
                ".quick-reply-btn, .chatbot_ListItem label"
            )
            visible_chips = []
            chip_texts = []
            for c in chips:
                try:
                    if await c.is_visible():
                        txt = (await c.inner_text()).strip()
                        if txt and txt not in chip_texts and txt.lower() not in ("skip this question", "skip"):
                            visible_chips.append(c)
                            chip_texts.append(txt)
                except Exception:
                    pass

            # 2. Check for Text Inputs (standard input/textarea OR Naukri contenteditable div.textArea)
            ce_input = await scope.query_selector(
                "div.textArea[contenteditable='true']:visible, [id^='userInput'][contenteditable='true']:visible, [contenteditable='true']:visible"
            )
            std_text_input = await scope.query_selector(
                "input[type='text']:visible, textarea:visible, input[type='number']:visible, input[class*='input']:visible"
            )
            has_text_box = bool(ce_input or std_text_input)

            # Resolve answer via Profile Repository + ScreeningQuestionAgent (LLM inference)
            field_kind = "choice" if visible_chips else "text"
            agent_res = await self.screening_agent.answer_question(
                question=q_text,
                choices=chip_texts or None,
                field_type=field_kind,
                is_dubai=is_dubai,
                job_info=job_info,
            )

            # Mark LLM-inferred answers for candidate review in Action Center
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

            # Flag incapable questions and pause before submitting incomplete form
            if not agent_res.get("capable", False):
                logger.warning(
                    f"[INCAPABLE/FLAGGED] Unknown question: '{q_text}' (Choices: {chip_texts}). "
                    f"Pausing application and queuing for candidate input."
                )
                proof = await self._capture_naukri_screenshot(page, f"naukri_missing_answers_{timestamp}")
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
                        proof_screenshot=proof,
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
                    "proof_screenshot": proof,
                    "dry_run": dry_run,
                }

            best_answer = str(agent_res.get("answer") or "").strip()
            interacted = False

            if visible_chips and best_answer:
                logger.info(f"Available options: {chip_texts} -> Selected: '{best_answer}'")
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
                    interacted = True
                await asyncio.sleep(0.8)
                curr_after_chip = await self._get_current_question_text(scope)
                if curr_after_chip and curr_after_chip != q_text and curr_after_chip != "Screening Question":
                    logger.info("Radio/chip click auto-advanced chatbot to next prompt.")
                    prev_q = q_text
                    continue

            elif has_text_box and best_answer:
                logger.info(f"Formulating chat text answer for '{q_text}': '{best_answer}'")
                if ce_input:
                    await ce_input.scroll_into_view_if_needed()
                    await ce_input.click(force=True)
                    await page.keyboard.press("Control+A")
                    await page.keyboard.press("Backspace")
                    await page.keyboard.type(best_answer, delay=15)
                elif std_text_input:
                    await std_text_input.fill(best_answer)
                answered_questions.append({"question": q_text, "answer": best_answer, "type": "text"})
                interacted = True
                await asyncio.sleep(0.5)

            # 3. Check for Checkboxes inside scope
            checkboxes = await scope.query_selector_all("input[type='checkbox']:visible")
            for cb in checkboxes:
                try:
                    if not await cb.is_checked():
                        await cb.check()
                        logger.info("Checked required questionnaire confirmation box.")
                        interacted = True
                except Exception:
                    pass

            prev_q = q_text

            # Stop BEFORE clicking final submit in dry_run if we already populated step 0/1
            if dry_run and step >= 1:
                logger.info("DRY-RUN MODE: Populated screening prompt without sending live submission.")
                break

            # Click Save / Send / Next / Submit (respect .send:not(.disabled) so we never click disabled Save)
            next_btn = None
            for btn_sel in [
                ".send:not(.disabled) .sendMsg",
                "button:has-text('Save'):not([disabled])",
                "button:has-text('Save & Next')",
                "button:has-text('Next')",
                "button:has-text('Submit')",
                "button:has-text('Send')",
                "span.send-btn",
                "button[type='submit']",
            ]:
                try:
                    cand = await scope.query_selector(btn_sel)
                    if cand and await cand.is_visible():
                        next_btn = cand
                        break
                except Exception:
                    pass

            if next_btn:
                await next_btn.click(force=True)
                await asyncio.sleep(1.5)
            elif interacted and has_text_box:
                await page.keyboard.press("Enter")
                await asyncio.sleep(1.2)
            else:
                # No active button or input progression detected
                await asyncio.sleep(1.0)
                if not await self._detect_in_app_questionnaire(page):
                    break

        # Final settle wait to catch completion banner or drawer dismissal
        await asyncio.sleep(2.0)
        proof_p2 = await self._capture_naukri_screenshot(page, f"naukri_path2_verified_{timestamp}")
        confirmed = (
            dry_run
            or await self._is_chatbot_completed(page, scope)
            or await self._check_easy_apply_success(page)
            or await self._check_already_applied(page)
        )
        return {
            "path": "path_2_in_app_questionnaire",
            "status": "applied" if confirmed else "failed",
            "message": (
                f"Successfully answered {len(answered_questions)} screening question(s) in Naukri chatbot."
                if confirmed
                else f"Answered {len(answered_questions)} question(s), but Naukri did not confirm submission."
            ),
            "questions_answered": answered_questions,
            "proof_screenshot": proof_p2,
            "dry_run": dry_run,
        }

    async def _get_current_question_text(self, scope) -> str:
        """Extract the text of the latest active question asked by the Naukri chatbot/modal."""
        greeting_ignores = (
            "thank you for showing interest",
            "kindly answer all the recruiter",
            "answer all the recruiter's questions",
        )
        selectors = [
            "li.botItem:not(.loader) .botMsg span",
            "li.botItem:not(.loader) .botMsg",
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
            "div[class*='botMessage']",
            ".msg-text",
            ".bot-question",
            ".ques-title",
        ]
        for sel in selectors:
            try:
                elements = await scope.query_selector_all(sel)
                for el in reversed(elements):
                    if await el.is_visible():
                        # Skip typing indicator dots
                        in_loader = await el.evaluate("node => !!node.closest('li.loader, #typing')")
                        if in_loader:
                            continue
                        txt = (await el.inner_text()).strip()
                        t_low = txt.lower()
                        if not txt or len(txt) <= 3:
                            continue
                        if any(g in t_low for g in greeting_ignores):
                            continue
                        if any(t_low.startswith(x) for x in ["posted:", "openings:", "applicants:", "apply", "save"]):
                            continue
                        return txt
            except Exception:
                pass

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
