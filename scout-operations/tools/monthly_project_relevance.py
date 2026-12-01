"""Explainable topical screening for monthly award matches."""
from collections import Counter
from math import log, sqrt
import re
from urllib.parse import unquote, urlsplit

from wpo_awards import is_wpo_459

FIELDS = ("Project Title", "Project Goal", "Project Description", "Research Keywords", "Method")
STOP = set("a an and are as at be by for from in into is it of on or that the their this to using was were will with project research noaa".split())
FUNDING = re.compile(r"(?m)^API exact funding reference: ([A-Z0-9-]+) (https://[^\s]+)$")


def tokens(text):
    return [word for word in re.findall(r"[a-z0-9]+", text.lower())
            if len(word) > 2 and word not in STOP]


def funding_references(doi, rationale):
    sources = {f"https://api.crossref.org/works/{doi}", f"https://api.datacite.org/dois/{doi}"}
    return {(award, url) for award, url in FUNDING.findall(rationale)
            if unquote(url).lower() in sources}


class ProjectRelevance:
    def __init__(self, details):
        self.projects = {row["Record ID"]: row for row in details}
        self.documents = {identity: Counter(tokens(" ".join(row.get(field) or "" for field in FIELDS)))
                          for identity, row in self.projects.items()}
        frequency = Counter(token for doc in self.documents.values() for token in doc)
        self.weights = {token: 1 + log((1 + len(details)) / (1 + count))
                        for token, count in frequency.items()}

    def compare(self, row, matches, refs, project_references=""):
        abstract = row.get("Brief Abstract") or ""
        text = " ".join((row.get("Title") or "", abstract,
                         project_references))
        words = Counter(tokens(text))
        unknown_weight = 1 + log(1 + len(self.projects))
        output = {term: count * self.weights.get(term, unknown_weight) for term, count in words.items()}
        output_norm = sqrt(sum(value * value for value in output.values()))
        normalized = " " + " ".join(tokens(text)) + " "
        results = []
        for match in matches:
            identity = match["Record ID"]
            project = self.projects[identity]
            doc = {term: count * self.weights[term] for term, count in self.documents[identity].items()}
            denom = output_norm * sqrt(sum(value * value for value in doc.values()))
            shared = sorted(words.keys() & doc.keys(), key=lambda term: (-self.weights[term], term))
            score = sum(output[t] * doc[t] for t in shared) / denom if denom else 0.0
            phrases = []
            for phrase in re.split(r"[,;|\n]", project.get("Research Keywords") or ""):
                terms = tokens(phrase)
                if len(terms) >= 2 and " " + " ".join(terms) + " " in normalized:
                    phrases.append(phrase.strip())
            title = " " + " ".join(tokens(project["Project Title"])) + " "
            exact = bool(re.search(r"(?<![\w-])" + re.escape(identity) + r"(?![\w-])", text, re.I)
                         or (len(tokens(project["Project Title"])) >= 3 and title in normalized))
            results.append({"project_id": identity, "project_title": project["Project Title"],
                            "tfidf_cosine": round(score, 4), "matched_phrases": sorted(set(phrases)),
                            "matched_terms": shared[:8], "exact_project_reference": exact})
        results.sort(key=lambda item: (-item["exact_project_reference"], -item["tfidf_cosine"], item["project_id"]))
        plausible = any(item["exact_project_reference"] or item["matched_phrases"]
                        or item["tfidf_cosine"] >= 0.12 for item in results)
        return {"projects": results, "ambiguous_parent": len(results) > 1,
                "abstract_present": bool(abstract.strip()),
                "relevance": "plausible" if plausible else "weak" if abstract.strip() else "insufficient_metadata",
                "funding_references": [{"award": award, "url": url} for award, url in sorted(refs)],
                "question": "Which exact output source, if any, attributes this work to the specific WPO-funded SPARK project?"}


def corroborated_project(doi, assessment, matches, refs, relevance):
    """Consume an explicit previously verified, output-specific public finding."""
    finding = assessment.get("project_attribution_evidence") or {}
    award = finding.get("award")
    project_id = finding.get("spark_record")
    if not (assessment.get("same_project_verified") is True
            and finding.get("doi") == doi
            and finding.get("wpo_project_verified") is True
            and award and not is_wpo_459(award)
            and any(a == award for a, _ in refs)
            and str(finding.get("statement", "")).strip()):
        return None
    try:
        source = urlsplit(finding.get("source_url") or "")
    except ValueError:
        return None
    if (source.scheme != "https" or not source.hostname or source.username
            or source.hostname in {"api.crossref.org", "api.datacite.org", "doi.org", "github.com"}):
        return None
    for project in matches:
        if (project["Record ID"] == project_id and award in re.findall(
                r"(?<![A-Z0-9-])NA\d{2}[A-Z0-9]{7,}(?:-[A-Z0-9]+)*(?![A-Z0-9-])",
                project.get("Award Number(s)", "").upper())
                and relevance.projects[project_id].get("Managing WPO Program", "").strip()):
            return finding
    return None


def pending_project_attribution(ledger):
    """Preserve explicit DOI-specific research holds across monthly batches."""
    holds = {}
    for row in ledger.get("entries", []) + ledger.get("archived_entries", []):
        hold = row.get("funding_attribution_hold") or {}
        if hold.get("status") == "pending_independent_project_evidence":
            holds[row["identity"].lower().removeprefix("doi:")] = hold
    return holds
