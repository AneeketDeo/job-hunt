import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.settings import settings
from src.core.logger import logger
from src.core.profile_repository import ProfileRepository


class PendingQuestionsManager:
    """Manages two queues for application screening questions:
      1. `pending_candidate_answer`: Questions the ScreeningQuestionAgent was incapable of answering
         or that triggered required-field validation errors. Flagged for user input + form resubmission.
      2. `ai_inferred_review`: Questions inferred by ScreeningQuestionAgent via LLM and filled on the
         candidate's behalf, surfaced in the dashboard for human review / confirmation / override.
    """

    FILE_PATH = settings.DATA_DIR / "pending_questions.json"

    def __init__(self):
        self._ensure_file()

    def _ensure_file(self) -> None:
        if not self.FILE_PATH.exists():
            self.FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(self.FILE_PATH, "w", encoding="utf-8") as f:
                json.dump({}, f, indent=2)

    @staticmethod
    def make_entry_id(job_id: str, question: str) -> str:
        """Create a deterministic unique ID per (job_id, question) so multiple questions per job never collide."""
        q_norm = (question or "").strip().lower()
        q_hash = hashlib.md5(q_norm.encode("utf-8")).hexdigest()[:8]
        return f"{job_id}__{q_hash}"

    def load_pending(self) -> Dict[str, Dict[str, Any]]:
        try:
            with open(self.FILE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Error loading {self.FILE_PATH}: {e}")
            return {}

    def save_pending(self, data: Dict[str, Dict[str, Any]]) -> None:
        with open(self.FILE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    def add_pending_question(
        self,
        job_id: str,
        title: str,
        company: str,
        url: str,
        location: str,
        question: str,
        choices: Optional[List[str]] = None,
        proof_screenshot: Optional[str] = None,
        platform: str = "naukri",
        reasoning: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Flag an unanswered/incapable screening question requiring candidate input before submission."""
        pending = self.load_pending()
        entry_id = self.make_entry_id(job_id, question)
        entry = {
            "entry_id": entry_id,
            "job_id": job_id,
            "platform": platform,
            "title": title,
            "company": company,
            "url": url,
            "location": location,
            "question": question,
            "choices": choices or [],
            "question_type": "choice" if choices else "text",
            "proof_screenshot": proof_screenshot,
            "reasoning": reasoning or "Agent could not determine answer with sufficient confidence.",
            "status": "pending_candidate_answer",
            "detected_at": datetime.now().isoformat(),
        }
        pending[entry_id] = entry
        self.save_pending(pending)
        logger.info(
            f"[FLAGGED] Unanswered screening question for [{title} @ {company}]: '{question}' (Choices: {choices})"
        )
        return entry

    def add_ai_review_question(
        self,
        job_id: str,
        title: str,
        company: str,
        url: str,
        location: str,
        question: str,
        ai_answer: str,
        reasoning: str = "",
        confidence: float = 0.85,
        choices: Optional[List[str]] = None,
        proof_screenshot: Optional[str] = None,
        platform: str = "naukri",
    ) -> Dict[str, Any]:
        """Log an LLM-inferred answer provided on behalf of the candidate so they can review it in the dashboard."""
        pending = self.load_pending()
        entry_id = self.make_entry_id(job_id, question)
        # Do not overwrite if already flagged as pending_candidate_answer for the same question
        if entry_id in pending and pending[entry_id].get("status") == "pending_candidate_answer":
            return pending[entry_id]

        entry = {
            "entry_id": entry_id,
            "job_id": job_id,
            "platform": platform,
            "title": title,
            "company": company,
            "url": url,
            "location": location,
            "question": question,
            "choices": choices or [],
            "question_type": "choice" if choices else "text",
            "ai_answer": ai_answer,
            "ai_reasoning": reasoning,
            "confidence": round(confidence, 2),
            "proof_screenshot": proof_screenshot,
            "status": "ai_inferred_review",
            "detected_at": datetime.now().isoformat(),
        }
        pending[entry_id] = entry
        self.save_pending(pending)
        logger.info(
            f"[AI-REVIEW] Marked LLM-inferred answer for dashboard review [{title} @ {company}]: '{question}' -> '{ai_answer}'"
        )
        return entry

    def get_flagged_questions(self) -> List[Dict[str, Any]]:
        """Return all incapable / validation-blocked questions waiting on the candidate."""
        pending = self.load_pending()
        items: List[Dict[str, Any]] = []
        for k, v in pending.items():
            status = v.get("status", "pending_candidate_answer")
            if status == "pending_candidate_answer":
                item = dict(v)
                item.setdefault("entry_id", k)
                items.append(item)
        return items

    def get_ai_review_questions(self) -> List[Dict[str, Any]]:
        """Return all LLM-inferred answers awaiting candidate review in the dashboard."""
        pending = self.load_pending()
        items: List[Dict[str, Any]] = []
        for k, v in pending.items():
            if v.get("status") == "ai_inferred_review":
                item = dict(v)
                item.setdefault("entry_id", k)
                items.append(item)
        return items

    def remove_pending(self, key_or_job_id: str) -> bool:
        """Remove an entry by exact entry_id or remove entries matching job_id."""
        pending = self.load_pending()
        removed = False
        if key_or_job_id in pending:
            del pending[key_or_job_id]
            removed = True
        else:
            to_del = [k for k, v in pending.items() if v.get("job_id") == key_or_job_id]
            for k in to_del:
                del pending[k]
                removed = True
        if removed:
            self.save_pending(pending)
            logger.info(f"Removed [{key_or_job_id}] from pending questions queue.")
        return removed

    def review_ai_answer(
        self,
        entry_id: str,
        action: str = "approve",
        override_answer: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Approve, dismiss, or override an AI-inferred answer from the dashboard."""
        pending = self.load_pending()
        entry = pending.get(entry_id)
        if not entry:
            return {"status": "error", "message": f"Review entry not found: {entry_id}"}

        question = entry.get("question", "")
        final_answer = (override_answer or "").strip() or entry.get("ai_answer", "")

        if action in ("approve", "override") and question and final_answer:
            repo = ProfileRepository()
            repo.add_qa_answer(question, final_answer)

        del pending[entry_id]
        self.save_pending(pending)
        return {
            "status": "success",
            "action": action,
            "entry_id": entry_id,
            "saved_answer": final_answer if action != "dismiss" else None,
        }

    async def resolve_and_reapply(
        self,
        job_id: str,
        question: str,
        answer: str,
        dry_run: bool = False,
        entry_id: Optional[str] = None,
        reapply: bool = True,
    ) -> Dict[str, Any]:
        """Save candidate answer to profile repository and optionally re-trigger auto-apply to resubmit."""
        logger.info(f"Resolving pending question for job [{job_id}]: '{question}' -> '{answer}' (reapply={reapply})")
        repo = ProfileRepository()
        repo.add_qa_answer(question, answer)

        pending = self.load_pending()
        target_key = entry_id if (entry_id and entry_id in pending) else self.make_entry_id(job_id, question)
        job_info = pending.get(target_key) or pending.get(job_id) or {}
        if not job_info:
            for k, v in pending.items():
                if v.get("job_id") == job_id:
                    job_info = v
                    target_key = k
                    break

        job_url = job_info.get("url")
        job_location = job_info.get("location", "Pune, India")
        platform = job_info.get("platform", "naukri")

        # Remove this specific resolved question immediately so user sees progress
        if target_key in pending:
            del pending[target_key]
            self.save_pending(pending)

        if not reapply:
            return {
                "status": "answer_saved",
                "job_id": job_id,
                "entry_id": target_key,
                "answer_saved": answer,
            }

        # Import apply engines dynamically to prevent circular imports
        from src.automation.browser_factory import safe_playwright_exec
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        scraper = NaukriJobScraper()
        ledger = scraper.load_applied_ledger()

        if not job_url:
            job_url = ledger.get(job_id, {}).get("url")

        if not job_url:
            return {"status": "error", "message": f"Job URL not found for ID: {job_id}"}

        async def _reapply_job(target_url: str, target_loc: str, is_dry: bool, plat: str):
            if plat == "naukri":
                apply_engine = NaukriAutoApplyEngine(headless=True, dry_run=is_dry)
                return await apply_engine.apply_to_job(
                    job_url=target_url,
                    location=target_loc,
                    dry_run=is_dry,
                )
            else:
                from src.automation.portal_apply_engine import MultiPortalApplyEngine
                portal_engine = MultiPortalApplyEngine(platform=plat, headless=True, dry_run=is_dry)
                return await portal_engine.apply_to_job(
                    job_url=target_url,
                    location=target_loc,
                    dry_run=is_dry,
                )

        app_res = await safe_playwright_exec(_reapply_job, job_url, job_location, dry_run, platform)
        app_status = app_res.get("status", "failed")
        normalized_status = "applied" if app_status in ("applied", "applied_successfully") else "failed"

        # Update ledger
        ledger[job_id] = {
            "job_id": job_id,
            "title": job_info.get("title") or ledger.get(job_id, {}).get("title", "GenAI Position"),
            "company": job_info.get("company") or ledger.get(job_id, {}).get("company", "Target Company"),
            "url": job_url,
            "location": job_location,
            "applied_at": datetime.now().isoformat(),
            "path": app_res.get("path", "path_3_external_ats"),
            "status": normalized_status,
            "dry_run": dry_run,
            "proof_screenshot": app_res.get("proof_screenshot"),
            "message": app_res.get("message"),
        }
        scraper.save_applied_ledger(ledger)

        # If completely applied, clear any remaining pending questions for this job_id
        if normalized_status == "applied":
            self.remove_pending(job_id)

        return {
            "status": "resolved_and_applied" if normalized_status == "applied" else "resolved_reapply_needs_attention",
            "job_id": job_id,
            "answer_saved": answer,
            "application_result": app_res,
        }
