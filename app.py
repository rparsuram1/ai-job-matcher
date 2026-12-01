import hashlib
import json
import re
import google.generativeai as genai
from pypdf import PdfReader
import requests
import streamlit as st

# 1. Page Config
st.set_page_config(
    page_title="Resume & Adzuna Job Matcher", page_icon="💼", layout="wide"
)

st.title("💼 Resume & Adzuna Job Matcher")
st.markdown(
    "Upload a resume to pull your role, skills, and location straight from"
    " the file, then fetch live jobs!"
)

# Initialize Session State without hardcoded defaults
for key, default in {
    "jobs": [],
    "extracted_title": "",
    "extracted_skills": "",
    "extracted_location": "",
    "resume_processed": False,
    "last_file_hash": None,
    "manual_search": "",
    "location_query": "",
}.items():
  if key not in st.session_state:
    st.session_state[key] = default

# 2. Load Keys Securely from Server-Side Secrets
try:
  gemini_key = st.secrets["GEMINI_API_KEY"]
  adzuna_app_id = st.secrets["ADZUNA_APP_ID"]
  adzuna_app_key = st.secrets["ADZUNA_APP_KEY"]
except Exception:
  st.error(
      "⚠️ Server API keys are not configured. Please set GEMINI_API_KEY,"
      " ADZUNA_APP_ID, and ADZUNA_APP_KEY in Streamlit secrets."
  )
  st.stop()


def _is_contact_or_placeholder_line(line: str) -> bool:
  lower = line.lower().strip()
  if not lower:
    return True
  if (
      "@" in line
      or "http" in lower
      or "linkedin" in lower
      or "github" in lower
  ):
    return True
  if re.search(r"\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}", line):
    return True
  if any(
      token in lower
      for token in (
          "city, state",
          "jane doe",
          "janedoe",
          "omit graduation year",
          "relevant current credential",
      )
  ):
    return True
  return False


def _split_merged_words(text: str) -> str:
  spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
  spaced = re.sub(r"([A-Z][a-z]+)([A-Z][a-z]+)", r"\1 \2", spaced)
  spaced = re.sub(r"\s*,\s*", ", ", spaced)
  return re.sub(r"\s+", " ", spaced).strip()


def _strip_name_prefix(text: str, candidate_name: str) -> str:
  cleaned = _split_merged_words(text)
  name_source = _split_merged_words(candidate_name)
  name_tokens = [
      part for part in re.findall(r"[A-Za-z]+", name_source) if len(part) >= 2
  ]
  if not name_tokens or len(name_tokens) > 6:
    return cleaned

  changed = True
  while changed:
    changed = False
    for token in name_tokens:
      updated = re.sub(
          rf"^{re.escape(token)}(?=[\s,|-]|$)", "", cleaned, flags=re.I
      ).strip(" ,|-")
      if updated != cleaned:
        cleaned = updated
        changed = True
  return cleaned


def _sanitize_location_value(location: str, candidate_name: str = "") -> str:
  cleaned = _strip_name_prefix(location or "", candidate_name)
  cleaned = re.sub(r"\s*,\s*", ", ", cleaned).strip(" ,|-")
  if not cleaned or _is_contact_or_placeholder_line(cleaned):
    return ""
  return cleaned


def _extract_clean_location(resume_text: str) -> str:
  if not resume_text:
    return ""

  lines = [line.strip() for line in resume_text.splitlines() if line.strip()]
  first_line = lines[0] if lines else ""
  name_words = {
      w.lower()
      for w in re.findall(r"[A-Za-z]{2,}", _split_merged_words(first_line))
  }

  normalized = _split_merged_words(resume_text[:1500])
  states = (
      "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|"
      "MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|"
      "WA|WV|WI|WY"
  )

  for match in re.finditer(
      rf"\b([A-Z][a-zA-Z.-]+(?:\s+[A-Z][a-zA-Z.-]+)?,\s*(?:{states}))\b",
      normalized,
  ):
    candidate = re.sub(r"\s*,\s*", ", ", match.group(1)).strip(" ,|-")
    if _is_contact_or_placeholder_line(candidate):
      continue
    parts = candidate.split()
    if len(parts) >= 3 and parts[0].rstrip(",").lower() in name_words:
      candidate = " ".join(parts[1:])
    cleaned = _sanitize_location_value(candidate, first_line)
    if cleaned:
      return cleaned

  return ""


def _quick_local_fallback(resume_text: str) -> dict:
  """Domain-agnostic fallback across corporate, admin, operations, and service resumes."""
  lines = [line.strip() for line in resume_text.splitlines() if line.strip()]
  text_lower = resume_text.lower()

  role_patterns = [
      r"\b(operations\s+(?:and\s+)?client\s+support\s+specialist|client\s+support\s+specialist|volunteer\s+coordinator|front\s+desk\s+(?:coordinator|volunteer|specialist)|administrative\s+assistant|customer\s+service\s+(?:representative|specialist)|office\s+coordinator)\b",
      r"\b((?:senior\s+|lead\s+|junior\s+)?(?:data\s+analyst|business\s+intelligence\s+(?:analyst|developer)|data\s+engineer|analytics\s+engineer|software\s+engineer|full[- ]stack\s+(?:engineer|developer)|backend\s+engineer|frontend\s+engineer|machine\s+learning\s+engineer|ai\s+engineer|product\s+manager|project\s+manager|program\s+manager|financial\s+analyst|marketing\s+manager|registered\s+nurse|accountant|operations\s+manager|sales\s+representative))\b",
  ]
  found_role = ""
  for pat in role_patterns:
    m = re.search(pat, text_lower)
    if m:
      raw_role = m.group(1)
      found_role = re.sub(
          r"\b(And|Of|The|In|For)\b",
          lambda x: x.group(1).lower(),
          raw_role.title(),
      )
      found_role = found_role[0].upper() + found_role[1:]
      break

  if not found_role:
    for line in lines[1:10]:
      first_part = line.split("|")[0].strip()
      if (
          not _is_contact_or_placeholder_line(first_part)
          and 2 <= len(first_part) <= 55
      ):
        found_role = first_part
        break

  found_location = _extract_clean_location(resume_text)

  skill_pool = [
      "Customer Service",
      "Client Support",
      "Conflict Resolution",
      "Scheduling",
      "Data Entry",
      "Spreadsheets",
      "Volunteer Coordination",
      "Operations",
      "Python",
      "SQL",
      "Power BI",
      "Tableau",
      "Snowflake",
      "SnowSQL",
      "DAX",
      "Power Query",
      "Power Apps",
      "Power Automate",
      "SSIS",
      "SSAS",
      "SSRS",
      "R",
      "Shiny",
      "Excel",
      "LangChain",
      "RAG",
      "Streamlit",
      "AWS",
      "Azure",
      "GCP",
      "Java",
      "JavaScript",
      "TypeScript",
      "React",
      "Node.js",
      "Docker",
      "Kubernetes",
      "Git",
      "Agile",
      "Scrum",
      "Project Management",
      "Financial Modeling",
      "Salesforce",
      "Communication",
  ]
  matched_skills = [
      s
      for s in skill_pool
      if re.search(rf"(?<!\w){re.escape(s)}(?!\w)", resume_text, re.I)
  ]

  return {
      "job_title": found_role,
      "skills": ", ".join(matched_skills[:8]),
      "location": found_location,
  }


@st.cache_data(show_spinner=False)
def extract_resume_info(file_hash: str, resume_text: str, api_key: str) -> dict:
  _ = file_hash
  snippet = resume_text[:3500]
  try:
    genai.configure(api_key=api_key)
    model = genai.GenerativeModel("gemini-1.5-flash")
    prompt = (
        "Extract accurate candidate details from this resume as strict JSON"
        " only (no markdown): "
        '{"job_title": "primary target role/title from experience or summary (never contact or placeholder text)", '
        '"skills": "comma-separated specific skills or competencies from the resume", '
        '"location": "real city, state if stated in the resume else empty string"}. '
        "Ignore placeholder text like 'City, State' or 'Jane Doe'.\n\n" + snippet
    )
    res = model.generate_content(
        prompt,
        generation_config={"temperature": 0.0, "max_output_tokens": 220},
        request_options={"timeout": 12},
    )
    raw = (res.text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw).strip()
    data = json.loads(raw)

    title = str(data.get("job_title", "")).strip()
    if _is_contact_or_placeholder_line(title):
      title = ""

    raw_skills = data.get("skills", "")
    skills = (
        ", ".join(str(s).strip() for s in raw_skills if str(s).strip())
        if isinstance(raw_skills, list)
        else str(raw_skills).strip()
    )

    first_line = next(
        (l.strip() for l in resume_text.splitlines() if l.strip()), ""
    )
    location = _sanitize_location_value(
        str(data.get("location", "")), first_line
    )

    if title or skills or location:
      return {"job_title": title, "skills": skills, "location": location}
  except Exception:
    pass

  return _quick_local_fallback(snippet)


# 3. Resume Upload (Content-Hash Check)
uploaded_file = st.file_uploader(
    "Upload your Resume (PDF)", type=["pdf"], key="resume_upload"
)

if uploaded_file is not None:
  file_bytes = uploaded_file.getvalue()
  file_hash = hashlib.sha256(file_bytes).hexdigest()

  if (
      not st.session_state.resume_processed
      or st.session_state.last_file_hash != file_hash
  ):
    try:
      reader = PdfReader(uploaded_file)
      resume_text = "\n".join(
          [page.extract_text() for page in reader.pages if page.extract_text()]
      ).strip()
    except Exception as e:
      st.error(f"Error reading PDF: {e}")
      resume_text = ""

    if resume_text:
      with st.spinner("⚡ Extracting profile..."):
        profile = extract_resume_info(file_hash, resume_text, gemini_key)
        st.session_state.extracted_title = profile["job_title"]
        st.session_state.extracted_skills = profile["skills"]
        st.session_state.extracted_location = profile["location"]
        st.session_state.manual_search = profile["job_title"]
        st.session_state.location_query = profile["location"]
        st.session_state.resume_processed = True
        st.session_state.last_file_hash = file_hash
        st.rerun()
    else:
      st.warning("No readable text found in this PDF.")
      st.session_state.resume_processed = False
      st.session_state.last_file_hash = file_hash
else:
  if (
      st.session_state.resume_processed
      or st.session_state.last_file_hash is not None
  ):
    st.session_state.extracted_title = ""
    st.session_state.extracted_skills = ""
    st.session_state.extracted_location = ""
    st.session_state.manual_search = ""
    st.session_state.location_query = ""
    st.session_state.resume_processed = False
    st.session_state.last_file_hash = None

# Only show extracted banners when a resume has been processed
if st.session_state.resume_processed and st.session_state.extracted_title:
  st.success(f"**Identified Target Role:** {st.session_state.extracted_title}")
if st.session_state.resume_processed and st.session_state.extracted_skills:
  st.info(f"**Core Skills Detected:** {st.session_state.extracted_skills}")
if st.session_state.resume_processed and st.session_state.extracted_location:
  st.caption(
      f"📍 **Location from Resume:** {st.session_state.extracted_location}"
  )

# Search Customization Filters in Sidebar (Populated from Resume)
st.sidebar.subheader("🔍 Search Customization")

# Clear Cache button BEFORE instantiating text_input widgets with key="manual_search" / "location_query"
if st.sidebar.button("🧹 Clear Cache & Re-extract"):
  st.cache_data.clear()
  st.session_state.extracted_title = ""
  st.session_state.extracted_skills = ""
  st.session_state.extracted_location = ""
  st.session_state.manual_search = ""
  st.session_state.location_query = ""
  st.session_state.resume_processed = False
  st.session_state.last_file_hash = None
  st.session_state.jobs = []
  st.rerun()

manual_search = st.sidebar.text_input(
    "Job Title / Keywords", key="manual_search"
)
location_query = st.sidebar.text_input("Location", key="location_query")

date_filter_options = {
    "Anytime": None,
    "Past 24 Hours": 1,
    "Past 3 Days": 3,
    "Past Week": 7,
    "Past Month": 30,
}
selected_date_label = st.sidebar.selectbox(
    "Date Posted", list(date_filter_options.keys()), index=0
)
max_days = date_filter_options[selected_date_label]

# Fetch Jobs Action
if st.button("🚀 Find Matching Jobs"):
  query_title = manual_search.strip()
  query_location = location_query.strip()
  if not query_title:
    st.warning("Upload a resume or enter Job Title / Keywords first.")
  else:
    fetched_jobs = []
    api_success = False

    with st.spinner(
        f"Searching Adzuna for '{query_title}'"
        + (f" in '{query_location}'..." if query_location else "...")
    ):
      try:
        api_url = "https://api.adzuna.com/v1/api/jobs/us/search/1"
        params = {
            "app_id": adzuna_app_id.strip(),
            "app_key": adzuna_app_key.strip(),
            "what": query_title,
            "content-type": "application/json",
        }
        if query_location:
          params["where"] = query_location
        if max_days is not None:
          params["max_days_old"] = max_days

        response = requests.get(api_url, params=params, timeout=12)

        if response.status_code == 200:
          job_data = response.json()
          if isinstance(job_data, dict):
            for job in job_data.get("results", []):
              fetched_jobs.append({
                  "job_title": job.get("title"),
                  "employer_name": job.get("company", {}).get(
                      "display_name", "Unknown Company"
                  ),
                  "job_city": job.get("location", {}).get("area", [""])[-1],
                  "job_state": "",
                  "job_description": job.get("description") or "",
                  "job_apply_link": job.get("redirect_url"),
              })
            if fetched_jobs:
              api_success = True
        else:
          st.sidebar.error(f"Adzuna API Error [{response.status_code}]")
      except requests.exceptions.Timeout:
        st.sidebar.warning("⚠️ Adzuna API request timed out.")
      except Exception as e:
        st.sidebar.error(f"Connection Error: {e}")

    if not api_success or not fetched_jobs:
      st.info("No live listings returned for that search.")
      st.session_state.jobs = []
    else:
      st.session_state.jobs = fetched_jobs

# Render Results from Session State
if st.session_state.jobs:
  st.subheader(f"🎯 Found {len(st.session_state.jobs)} Matching Opportunities")
  for idx, job in enumerate(st.session_state.jobs):
    if not isinstance(job, dict):
      continue

    title = job.get("job_title", "N/A")
    company = job.get("employer_name", "N/A")
    city = job.get("job_city", "")
    state = job.get("job_state", "")
    location_display = f"{city}, {state}".strip(", ") or "Location Varies"
    desc = job.get("job_description", "No description provided.")
    apply_link = job.get("job_apply_link")

    st.markdown(f"### {idx+1}. {title} at **{company}**")
    st.caption(f"📍 Location: {location_display}")
    st.write(desc[:350] + ("..." if len(desc) > 350 else ""))

    if apply_link:
      st.markdown(
          f'<a href="{apply_link}" target="_blank">🔗 Apply Directly for this'
          " Job</a>",
          unsafe_allow_html=True,
      )
    else:
      st.write("🔗 Direct application link currently unavailable.")
    st.divider()
else:
  st.info(
      "👈 Upload a resume to populate your search filters, then click 'Find"
      " Matching Jobs'."
  )