from pydantic import BaseModel, Field, EmailStr, field_validator
from typing import Annotated, List, Optional
from uuid import UUID

VALID_TEMPLATES = ("jakes_resume", "classic_ivy", "compact_onepage")
MAX_JD_CHARS = 10_000
# Resume YAML comes from at most 12,000 characters of resume text; 40,000 leaves room for markup
MAX_RESUME_YAML_CHARS = 40_000


def _validate_uuid(v: Optional[str]) -> Optional[str]:
    if v is None or v == "":
        return None
    try:
        return str(UUID(str(v)))
    except ValueError:
        raise ValueError("must be a valid UUID")


def _validate_template(v: Optional[str]) -> Optional[str]:
    if v is None or v == "":
        return None
    if v not in VALID_TEMPLATES:
        raise ValueError(f"template must be one of: {', '.join(VALID_TEMPLATES)}")
    return v


# ==================== AI PROVIDER CONFIG (BYOK) ====================

class AIProviderConfig(BaseModel):
    """Bring-Your-Own-Key AI provider configuration.
    Sent by the extension on every LLM-backed request.
    The api_key is never stored in the database.
    """
    provider: Annotated[str,  Field(...,  description="Provider name: openai | anthropic | google | groq | openrouter")]
    api_key:  Annotated[str,  Field(...,  description="The user's API key for this provider", min_length=8)]
    model:    Annotated[Optional[str], Field(None, description="Model name override. Falls back to provider default if omitted.")]


# ==================== AUTHENTICATION SCHEMAS ====================

class UserSignup(BaseModel):
    email:       Annotated[EmailStr, Field(..., description="Email of the user")]
    password:    Annotated[str,      Field(..., description="User's password", min_length=6, max_length=128)]
    full_name:   Annotated[Optional[str], Field(None, description="User's full name", max_length=120)]


class UserLogin(BaseModel):
    email:    Annotated[EmailStr, Field(..., description="Email of the user")]
    password: Annotated[str,      Field(..., description="Password of the user")]


class ForgotPasswordRequest(BaseModel):
    email: Annotated[EmailStr, Field(..., description="Email of the account to reset")]


class ResetPasswordRequest(BaseModel):
    token:        Annotated[str, Field(..., min_length=10, max_length=200)]
    new_password: Annotated[str, Field(..., min_length=6, max_length=128)]


class GoogleAuthRequest(BaseModel):
    access_token: str = Field(..., min_length=10, max_length=4096)


class AuthResponse(BaseModel):
    access_token:     str           = Field(description="JWT access token")
    token_type:       str           = Field(default="bearer", description="Token type")
    user_id:          str           = Field(description="User's UUID")
    email:            str           = Field(description="User's email")
    full_name:        Optional[str] = Field(description="User's full name")
    plan:             str           = Field(description="User plan: free or pro")
    has_resume:       bool          = Field(description="Whether the user has uploaded a resume")
    resume_filename:  Optional[str] = Field(None, description="Filename of the user's current resume, if any")
    email_verified:   bool          = Field(default=False, description="Whether the user's email has been verified")
    is_byok_allowed:  bool          = Field(default=False, description="Whether user can use custom API keys")
    is_admin:         bool          = Field(default=False, description="Whether user has admin privileges")
    weekly_usage:     int           = Field(description="Generations used this week")
    weekly_limit:     int           = Field(description="Max generations allowed per week for their plan")
    weekly_analysis_usage: int      = Field(default=0, description="ATS analyses used this week")
    weekly_analysis_limit: int      = Field(default=15, description="Max ATS analyses allowed per week for their plan")
    daily_usage:      int           = Field(default=0, description="Generations made today")
    monthly_usage:    int           = Field(default=0, description="Generations made this calendar month")
    onboarding_step:     str        = Field(default="resume", description="resume | projects | achievements | done")
    onboarding_complete: bool       = Field(default=False, description="Whether website onboarding is finished")
    setup_required:      bool       = Field(default=False, description="True when the extension must wait for onboarding")



class UserProfile(BaseModel):
    user_id:          str
    email:            str
    full_name:        Optional[str]
    plan:             str
    has_resume:       bool
    resume_filename:  Optional[str]
    resume_uploaded_at: Optional[str]
    is_byok_allowed:  bool = False
    is_admin:         bool = False
    weekly_usage:     int
    weekly_limit:     int
    weekly_analysis_usage: int = 0
    weekly_analysis_limit: int = 15
    daily_usage:      int = 0
    monthly_usage:    int = 0
    created_at:       str


# ==================== JOB DESCRIPTION SCHEMAS ====================

class parsedJobDescription(BaseModel):
    skills:          Annotated[list[str], Field(..., description="Required Skills")]
    job_description: Annotated[str,       Field(..., description="Job Description")]
    job_title:       Annotated[str,       Field(..., description="Job Title")]


# ==================== ATS SCORING SCHEMAS ====================

class CalculateATS(BaseModel):
    job_desc:     Annotated[str, Field(..., description="Job Description provided by the user", min_length=50, max_length=MAX_JD_CHARS)]
    jd_cache_id:  Optional[str] = Field(None, description="ID of a previously parsed and cached JD. If provided the LLM parse step is skipped.")
    ai_config:    Optional[AIProviderConfig] = Field(None, description="BYOK AI provider configuration (optional for standard users)")

    _check_cache_id = field_validator("jd_cache_id")(_validate_uuid)



class ATS(BaseModel):
    ats_score: Annotated[int, Field(..., description="ATS score of the resume according to the job description", ge=0, le=100)]
    reason:    Annotated[str, Field(description="Reason for the score")]


class KeywordMatch(BaseModel):
    """Detailed keyword matching analysis"""
    matched_keywords:           List[str] = Field(description="Keywords from JD found in resume")
    missing_critical_keywords:  List[str] = Field(description="Must-have keywords missing")
    missing_important_keywords: List[str] = Field(description="Nice-to-have keywords missing")
    keyword_density_score:      float     = Field(description="0-100 score for keyword coverage")


class SkillsAnalysis(BaseModel):
    """Technical and soft skills alignment"""
    matched_technical_skills: List[str]
    missing_technical_skills: List[str]
    matched_soft_skills:      List[str]
    missing_soft_skills:      List[str]
    skills_alignment_score:   float = Field(description="0-100")


class ExperienceAlignment(BaseModel):
    """Experience relevance analysis"""
    relevant_years:   float = Field(description="Years of relevant experience")
    required_years:   float = Field(description="Required years from JD")
    role_alignment:   str   = Field(description="How well roles match (High/Medium/Low)")
    experience_score: float = Field(description="0-100")


class FormattingScore(BaseModel):
    """ATS-friendly formatting check"""
    has_clear_sections:    bool
    uses_standard_headers: bool
    bullet_point_quality:  str   = Field(description="Excellent/Good/Poor")
    readability_score:     float = Field(description="0-100")


class DetailedATS(BaseModel):
    """Comprehensive ATS analysis with breakdown"""
    overall_score: float = Field(description="Final ATS score 0-100", ge=0, le=100)

    keyword_analysis:     KeywordMatch
    skills_analysis:      SkillsAnalysis
    experience_alignment: ExperienceAlignment
    formatting_score:     FormattingScore

    keyword_weight_score:    float = Field(description="Weighted keyword score (40% of total)")
    skills_weight_score:     float = Field(description="Weighted skills score (30% of total)")
    experience_weight_score: float = Field(description="Weighted experience score (20% of total)")
    formatting_weight_score: float = Field(description="Weighted formatting score (10% of total)")

    strengths:                List[str] = Field(description="Top 3-5 strengths")
    critical_improvements:    List[str] = Field(description="Must-fix issues")
    recommended_improvements: List[str] = Field(description="Nice-to-have improvements")

    match_level:           str = Field(description="Excellent/Good/Fair/Poor")
    likelihood_to_pass_ats: str = Field(description="High/Medium/Low")


# ==================== OPTIMIZATION REQUEST SCHEMAS ====================

class OptimizeResumeRequest(BaseModel):
    job_desc:           Annotated[str, Field(..., description="Job Description provided by the user", min_length=50, max_length=MAX_JD_CHARS)]
    jd_cache_id:        Optional[str]   = Field(None,  description="ID of a previously parsed and cached JD. If provided, the LLM JD parse step is skipped.")
    # Accepted so older extension builds keep working, but ignored: the server uses the score it
    # saved when this resume was analyzed against this job (or scores the resume itself).
    original_ats_score: Optional[float] = Field(None,  description="Ignored. The server uses its own saved analysis of this resume against this job.", ge=0, le=100)
    ai_config:          Optional[AIProviderConfig] = Field(None, description="BYOK AI provider configuration (optional for standard users)")
    template:           Optional[str]   = Field(None, description="Target template: jakes_resume | classic_ivy | compact_onepage. Defaults to the user's saved template.")

    _check_cache_id = field_validator("jd_cache_id")(_validate_uuid)
    _check_template = field_validator("template")(_validate_template)


# ==================== KEY VALIDATION SCHEMA ====================

class ValidateKeyRequest(BaseModel):
    """Used by POST /validate-key to test a user's API key."""
    provider: Annotated[str, Field(..., description="Provider name")]
    api_key:  Annotated[str, Field(..., description="The user's API key", min_length=8)]
    model:    Annotated[Optional[str], Field(None, description="Optional model override")]


class OptimizedResumeResponse(BaseModel):
    original_score:        float     = Field(description="Original ATS score before optimization")
    optimized_score:       float     = Field(description="Predicted ATS score after optimization")
    score_improvement:     float     = Field(description="Score delta")
    optimized_resume_yaml: str       = Field(description="The optimized resume in YAML format")
    improvements_made:     List[str] = Field(description="List of key improvements made")
    keywords_added:        List[str] = Field(description="Keywords integrated from job description")
    match_level:           str       = Field(description="Excellent/Good/Fair/Poor")
    weekly_usage:          int       = Field(description="Generations used this week after this call")
    weekly_limit:          int       = Field(description="Total allowed generations per week")
    actual_page_count:     Optional[int] = Field(1, description="Number of compiled PDF pages")
    iterations_used:       Optional[int] = Field(1, description="Optimization critique iterations executed")



# ==================== PDF GENERATION SCHEMAS ====================

class GeneratePDFRequest(BaseModel):
    resume_yaml: Optional[str] = Field(
        None,
        description="YAML string of the resume to render. If omitted, the user's stored base resume is used.",
        max_length=100_000,
    )
    template: Optional[str] = Field(
        None,
        description="Template identifier: jakes_resume | classic_ivy | compact_onepage. Defaults to the user's saved template.",
    )
    return_tex: Optional[bool] = Field(
        False,
        description="If True, returns the generated raw .tex LaTeX source code instead of compiling to PDF.",
    )

    _check_template = field_validator("template")(_validate_template)


# ==================== EXPLAIN CHANGES SCHEMAS ====================

class BulletChange(BaseModel):
    section: str = Field(description="Section or role, e.g. 'Product Development Intern @ Supervity' or 'Projects: Postify'")
    original: Optional[str] = Field(None, description="Original bullet text before optimization (if applicable)")
    optimized: str = Field(description="Optimized bullet text")
    reason: str = Field(description="Strategic rationale for the enhancement (e.g. quantified impact, STAR format, woven keywords)")


class ChangeExplanationResponse(BaseModel):
    summary_rationale: Optional[str] = Field(None, description="How the professional summary was repositioned for the role")
    key_enhancements: List[BulletChange] = Field(default_factory=list, description="Top impactful bullet transformations")
    skills_strategy: List[str] = Field(default_factory=list, description="Key skills added or prioritized to beat ATS screening")
    preservation_notes: str = Field(
        default="Education, degrees, institutions, company names, and dates were strictly preserved from your base resume.",
        description="Factual guardrail confirmation"
    )


class ExplainChangesRequest(BaseModel):
    # Length caps keep one request from sending a huge prompt on the server's AI key
    original_yaml: Optional[str] = Field(None, max_length=MAX_RESUME_YAML_CHARS, description="Original resume YAML. If omitted, uses current user's base resume.")
    optimized_yaml: str = Field(..., max_length=MAX_RESUME_YAML_CHARS, description="Optimized resume YAML to explain")
    job_description: Optional[str] = Field(None, max_length=MAX_JD_CHARS, description="Target job description")
    optimization_id: Optional[str] = Field(None, description="ID of the saved optimization being explained. Its saved explanation is returned when there is one.")
    ai_config: Optional[AIProviderConfig] = Field(None, description="Optional BYOK configuration")

    _check_optimization_id = field_validator("optimization_id")(_validate_uuid)


# ==================== ADMIN SCHEMAS (PILLAR 1) ====================

class AdminUserItem(BaseModel):
    user_id:        str
    email:          str
    full_name:      Optional[str] = None
    plan:           str = "free"
    is_byok_allowed: bool = False
    is_admin:       bool = False
    email_verified: bool = False
    weekly_usage:   int = 0
    weekly_limit:   int = 5
    created_at:     Optional[str] = None


class AdminUserListResponse(BaseModel):
    users:       List[AdminUserItem]
    total_count: int
    page:        int
    page_size:   int


class UpdateUserBYOKRequest(BaseModel):
    is_byok_allowed: bool


class UpdateUserPlanRequest(BaseModel):
    plan: str  # "free" | "pro"
