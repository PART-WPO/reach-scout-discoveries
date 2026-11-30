import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from monthly_project_relevance import ProjectRelevance, corroborated_project, funding_references


class MonthlyProjectRelevanceTests(unittest.TestCase):
    def test_similarity_and_exact_reference_leave_two_parents_ambiguous(self):
        projects = [
            {"Record ID": "spark-1", "Project Title": "Mountain Radar Calibration",
             "Research Keywords": "mountain radar", "Method": "Dual polarization"},
            {"Record ID": "spark-2", "Project Title": "Mountain Radar Intercomparison",
             "Research Keywords": "mountain radar", "Project Description": "Dual polarization observations"},
        ]
        model = ProjectRelevance(projects)
        result = model.compare({"Title": "Mountain radar calibration with dual polarization"},
                               projects, set(), project_references="spark-2")
        self.assertEqual(result["relevance"], "plausible")
        self.assertTrue(result["ambiguous_parent"])
        self.assertTrue(all(project["exact_project_reference"] for project in result["projects"]))
        self.assertTrue(all(project["tfidf_cosine"] > 0 for project in result["projects"]))
        self.assertIsNone(corroborated_project("10.1234/output", {"same_project_verified": True},
                                                projects, set(), model))

    def test_exact_award_reference_cannot_be_borrowed_from_another_doi(self):
        self.assertEqual(funding_references(
            "10.1234/output",
            "API exact funding reference: NA22OAR4590179 https://api.crossref.org/works/10.1234/other\n"
            "API exact funding reference: NA25OARX459C0342-T1-01 https://api.datacite.org/dois/10.1234/output"
        ), {("NA25OARX459C0342-T1-01", "https://api.datacite.org/dois/10.1234/output")})
