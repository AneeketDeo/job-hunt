import json
import re
from typing import Any, Dict, List, Optional

from config.settings import settings
from src.core.logger import logger
from src.core.llm_router import LLMRouter
from src.core.profile_repository import ProfileRepository


class ScreeningQuestionAgent:
    """Dedicated Autonomous Agent for resolving complex or unseen application screening questions.

    Ingests the candidate's full profile, compensation targets, career goals, and job context
    to perform LLM-backed inference:
      - When confident (`capable=True`): produces a truthful, well-formatted answer and marks it
        for candidate review in the Command Center dashboard.
      - When uncertain or lacking required facts (`capable=False`): explicitly refuses to guess,
        flags the question to the candidate in the Action Center, and pauses submission until answered.
    """

    # Sensitive/private patterns the agent must never hallucinate or guess
    INCAPABLE_PATTERNS = [
        r"\bpassport\s*(number|no|#)\b",
        r"\bpan\s*(card|number|no)\b",
        r"\baadhaar\b",
        r"\bssn\b",
        r"\bsocial\s*security\b",
        r"\bdate\s*of\s*birth\b",
        r"\bdob\b",
        r"\bbirth\s*date\b",
        r"\bdriver'?s?\s*license\b",
        r"\bbank\s*account\b",
        r"\buan\s*number\b",
        r"\breference\s*(name|phone|email|contact)\b",
        r"\bemergency\s*contact\b",
        r"\bsalary\s*slip\b",
        r"\bpayslip\b",
    ]

    def __init__(self, llm_router: Optional[LLMRouter] = None, profile_repo: Optional[ProfileRepository] = None):
        self.llm_router = llm_router or LLMRouter()
        self.profile_repo = profile_repo or ProfileRepository()

    def build_candidate_goals_context(self, is_dubai: bool = False) -> str:
        """Assemble complete candidate profile, skills, constraints, and career goals for LLM reasoning."""
        profile = self.profile_repo.load()
        personal = profile.get("personal", {})
        comp = profile.get("compensation", {})
        edu = profile.get("education", {})
        exp = profile.get("experience", {})
        urls = profile.get("urls", {})
        skills = profile.get("skills", [])
        summary = profile.get("summary", "")
        qa_bank = profile.get("qa_bank", {})

        yoe = float(personal.get("years_of_experience", 3))
        months_exp = int(round(yoe * 12))

        context_payload = {
            "identity": {
                "full_name": personal.get("full_name", "Aneeket Deo"),
                "email": personal.get("email", "aneeketdeowork@gmail.com"),
                "phone": personal.get("phone", "+919922425315"),
                "current_location": personal.get("current_location", "Pune, India"),
                "address": personal.get("address", "Pune, Maharashtra, India"),
                "pin_code": personal.get("pin_code", "411057"),
                "country": personal.get("country", "India"),
                "citizenship": personal.get("citizenship", "Indian"),
                "gender": personal.get("gender", "Male"),
                "valid_passport": personal.get("valid_passport", True),
            },
            "career_goals_and_targets": {
                "target_roles": [
                    "Principal GenAI Engineer",
                    "Senior GenAI Developer",
                    "Agentic Systems Architect",
                    "AI / LLM Engineer",
                    "Python Backend / Full-Stack AI Engineer",
                ],
                "target_locations": personal.get("target_locations", ["Pune, India", "Dubai, UAE"]),
                "active_target_region": "Dubai, UAE" if is_dubai else "Pune, India",
                "work_mode_preference": "Open to Hybrid (e.g., 2-3 days office / 2-3 days WFH), Onsite in Pune or Dubai, and Remote",
                "relocation_readiness": "Immediately ready to relocate to Dubai, UAE upon offer; already based in Pune, India",
                "notice_period": personal.get("notice_period") or qa_bank.get("notice_period") or f"{personal.get('notice_period_days', 0)} days",
                "serving_notice_period": personal.get("serving_notice_period", False),
                "last_working_day": personal.get("last_working_day", "26/11/2026"),
                "immediate_joiner": self.profile_repo._is_immediate_joiner(profile),
                "interview_availability": "Available on short notice for virtual or in-person interviews",
                "compensation_goals": {
                    "current_ctc_india": f"{comp.get('current_ctc_lpa', 14)} LPA",
                    "active_offer_in_hand": f"Yes, holding an active offer of {comp.get('current_offer_lpa', 14)} LPA",
                    "expected_ctc_india": f"{comp.get('expected_ctc_min_lpa', 18.5)} - {comp.get('expected_ctc_ideal_lpa', 21.5)} LPA",
                    "expected_salary_dubai": f"AED {comp.get('dubai_min_aed_monthly', 18000)} - {comp.get('dubai_expected_aed_monthly', 22000)} / month",
                    "negotiable": comp.get("is_negotiable", True),
                },
            },
            "experience_and_education": {
                "current_employer": exp.get("current_company", "Enterprise AI Solutions"),
                "current_designation": exp.get("current_designation", "GenAI Systems Engineer"),
                "total_experience_years": yoe,
                "total_experience_months": months_exp,
                "industry": exp.get("industry", "Artificial Intelligence / Software Development"),
                "degree": edu.get("degree", "Bachelor of Engineering (B.E.) / B.Tech in Computer Science"),
                "university": edu.get("university", "Savitribai Phule Pune University"),
                "graduation_year": edu.get("graduation_year", 2021),
                "gpa": edu.get("gpa_or_percentage", "8.2 CGPA / 82%"),
                "skills": skills,
                "professional_summary": summary,
            },
            "urls": urls,
            "compliance_and_disclosures": {
                "work_authorization_india": "Legally authorized to work in India (Citizen, no visa sponsorship required)",
                "work_authorization_uae": "Requires standard employer employment visa sponsorship for UAE",
                "blood_relatives_or_family_at_employer": "No",
                "former_employee_at_employer": "No",
                "conflict_of_interest": "No",
                "criminal_record": "No",
                "pf_overlap_or_dual_employment": "No",
                "eeo_disability_veteran": "No / Decline to self-identify",
            },
            "verified_qa_history": qa_bank,
        }
        return json.dumps(context_payload, indent=2)

    async def answer_question(
        self,
        question: str,
        choices: Optional[List[str]] = None,
        field_type: str = "text",
        is_dubai: bool = False,
        job_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate a screening question using Profile Rules first, then LLM Inference.

        Returns:
            {
                "capable": bool,
                "answer": str,
                "confidence": float,
                "source": "profile_rule" | "agent_llm_inferred" | "incapable",
                "needs_human_review": bool,
                "reasoning": str,
            }
        """
        q_clean = (question or "").strip()
        if not q_clean:
            return {
                "capable": False,
                "answer": "",
                "confidence": 0.0,
                "source": "incapable",
                "needs_human_review": True,
                "reasoning": "Empty question prompt on screen.",
            }

        q_lower = q_clean.lower()

        # 0. Guard sensitive PII / private ID questions that must never be guessed
        for pattern in self.INCAPABLE_PATTERNS:
            if re.search(pattern, q_lower):
                logger.warning(f"[ScreeningAgent] Sensitive/private field detected ('{q_clean}'). Flagging for user.")
                return {
                    "capable": False,
                    "answer": "",
                    "confidence": 0.0,
                    "source": "incapable",
                    "needs_human_review": True,
                    "reasoning": "Requests private identification or confidential details not stored in profile.",
                }

        # 1. Fast-path deterministic check via ProfileRepository
        rule_res = self.profile_repo.get_answer_details(q_clean, choices=choices, is_dubai=is_dubai)
        if rule_res.get("is_known") and rule_res.get("answer"):
            ans_str = str(rule_res["answer"]).strip()
            # Sanity check: ensure if choices exist, rule_res matched one of them properly
            if choices:
                matched_choice = self._match_exact_choice(ans_str, choices)
                if matched_choice:
                    return {
                        "capable": True,
                        "answer": matched_choice,
                        "confidence": 0.98,
                        "source": "profile_rule",
                        "needs_human_review": False,
                        "reasoning": f"Matched verified profile rule ({rule_res.get('reason')}).",
                    }
            else:
                return {
                    "capable": True,
                    "answer": ans_str,
                    "confidence": 0.98,
                    "source": "profile_rule",
                    "needs_human_review": False,
                    "reasoning": f"Matched verified profile rule ({rule_res.get('reason')}).",
                }

        # 2. Engage LLM Inference with full candidate profile + goals + job context
        candidate_ctx = self.build_candidate_goals_context(is_dubai=is_dubai)
        job_ctx = json.dumps(job_info or {}, indent=2)

        system_prompt = (
            "You are the Candidate's Autonomous Screening Question Agent.\n"
            "Your job is to accurately answer employer screening questions on behalf of the candidate, "
            "using ONLY the verified Candidate Profile & Career Goals provided below.\n\n"
            f"=== CANDIDATE PROFILE & GOALS ===\n{candidate_ctx}\n\n"
            f"=== TARGET JOB CONTEXT ===\n{job_ctx}\n\n"
            "STRICT RULES:\n"
            "1. HONESTY & ACCURACY: Never invent credentials, years of experience, companies, IDs, or certifications not supported by the profile.\n"
            "2. CAPABILITY CHECK ('capable'):\n"
            "   - Set capable=true if the question can be answered accurately from the profile, career goals, or reasonable engineering alignment (e.g., open skills aligned to JD, work mode, notice period, compensation, work authorization, location, relatives/conflicts, standard HR questions).\n"
            "   - Set capable=false (with empty answer \"\") if the question asks for private numbers/IDs, confidential documents, ambiguous company-specific programs, exact dates/salaries not in profile, or mandatory technical attestations/experience in an unrelated domain that cannot be answered honestly.\n"
            "3. FORMAT DISCIPLINE:\n"
            "   - If 'choices' are provided (dropdown/radio/combobox), 'answer' MUST be the EXACT string of one item from 'choices'.\n"
            "   - Pay strict attention to units! E.g. if '(in Months)' -> output '36', if '(days)' -> output '30', if 'number' field -> digits only.\n"
            "   - For single-line 'text' fields (like 'Relevant Skill', 'Current Employer', 'City'), keep answer concise and directly on-point (no multi-sentence essays).\n"
            "   - For 'textarea' fields (cover letter, pitch, summary), write 2-3 strong sentences tailored to the Job Context.\n"
            "4. CONFIDENCE: Return confidence between 0.0 and 1.0. Any confidence < 0.65 will be automatically flagged for the candidate.\n\n"
            "Respond strictly with JSON:\n"
            "{\n"
            '  "capable": true/false,\n'
            '  "confidence": 0.0-1.0,\n'
            '  "answer": "exact answer string or empty if incapable",\n'
            '  "reasoning": "1 short sentence explaining why this answer matches candidate profile/goals or why incapable"\n'
            "}"
        )

        user_prompt = (
            f"Question / Field Prompt: {q_clean}\n"
            f"Field Type: {field_type}\n"
            f"Available Choices: {json.dumps(choices) if choices else 'None (Free Input)'}"
        )

        logger.info(f"[ScreeningAgent] Analyzing question via LLM inference: '{q_clean[:70]}' (choices={choices})")
        llm_data = await self.llm_router.generate_json(prompt=user_prompt, system_prompt=system_prompt)

        if isinstance(llm_data, dict) and llm_data:
            capable = bool(llm_data.get("capable", False))
            try:
                confidence = float(llm_data.get("confidence", 0.0))
            except (TypeError, ValueError):
                confidence = 0.0
            raw_ans = str(llm_data.get("answer") or "").strip()
            reasoning = str(llm_data.get("reasoning") or "").strip()

            if capable and confidence >= 0.65 and raw_ans:
                final_ans = raw_ans
                if choices:
                    matched = self._match_exact_choice(raw_ans, choices)
                    if not matched:
                        logger.warning(
                            f"[ScreeningAgent] LLM choice '{raw_ans}' did not match available options {choices}. Flagging for user."
                        )
                        return {
                            "capable": False,
                            "answer": "",
                            "confidence": confidence,
                            "source": "incapable",
                            "needs_human_review": True,
                            "reasoning": f"Inferred answer '{raw_ans}' did not match strict dropdown options: {choices}",
                        }
                    final_ans = matched

                logger.info(
                    f"[ScreeningAgent] Inferred answer for '{q_clean[:50]}' -> '{final_ans}' (conf={confidence:.2f})"
                )
                return {
                    "capable": True,
                    "answer": final_ans,
                    "confidence": confidence,
                    "source": "agent_llm_inferred",
                    "needs_human_review": True,
                    "reasoning": reasoning or "Inferred by ScreeningQuestionAgent from candidate profile & career goals.",
                }

            logger.warning(
                f"[ScreeningAgent] Agent marked incapable (capable={capable}, conf={confidence:.2f}): {reasoning}"
            )
            return {
                "capable": False,
                "answer": "",
                "confidence": confidence,
                "source": "incapable",
                "needs_human_review": True,
                "reasoning": reasoning or "ScreeningQuestionAgent determined insufficient profile certainty to answer.",
            }

        # 3. LLM unavailable fallback
        logger.warning(f"[ScreeningAgent] LLM unavailable for unknown question '{q_clean[:60]}'. Flagging for user.")
        return {
            "capable": False,
            "answer": "",
            "confidence": 0.0,
            "source": "incapable",
            "needs_human_review": True,
            "reasoning": "No rule match and LLM inference service unavailable; flagged for manual candidate input.",
        }

    @staticmethod
    def _match_exact_choice(candidate: str, choices: List[str]) -> Optional[str]:
        """Match candidate answer string cleanly to one of the UI choices."""
        if not choices or not candidate:
            return None
        cand_l = candidate.strip().lower()
        # 1. Exact case-insensitive match
        for c in choices:
            if c.strip().lower() == cand_l:
                return c
        # 2. Substring match (avoid matching 'no' inside 'unknown' or 'yes/no')
        for c in choices:
            cl = c.strip().lower()
            if len(cl) >= 2 and (cand_l == cl or (len(cand_l) > 3 and (cand_l in cl or cl in cand_l))):
                return c
        return None
