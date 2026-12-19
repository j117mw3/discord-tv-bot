from unittest import TestCase
import stremio_accounts as accounts
class Accounts(TestCase):
    def row(self,title):
        return {"title":title,"gf3_token":"test-"+title}
    def test_same_title_stays_separate(self):
        rows={i:self.row(t) for i,t in enumerate(("Show · Season 1 （Goonflix）","Show · Season 1 （alice）","Show （bob）"))}
        self.assertEqual([v["label"] for v in accounts.grouped(rows,"goonflix").values()],["Show"])
        self.assertEqual([v["label"] for v in accounts.grouped(rows,"personal").values()],["Show · alice","Show · bob"])
    def test_unknown_account_not_assigned(self):
        rows={"a":self.row("Show · Season 1"),"b":self.row("Show （Goonflix）")}
        self.assertEqual([v["account"] for v in accounts.grouped(rows,"personal").values()],["Unknown account"])
    def test_resume_and_season_share_account_group(self):
        rows={i:self.row(t) for i,t in enumerate(("Show · Season 1 （tester）","Show · Resume S1E3 （tester）"))}
        [group]=accounts.grouped(rows,"personal").values()
        self.assertEqual({r["label"] for r in group["seasons"].values()},{"Season 1","Resume S1E3"})
        self.assertTrue(accounts.needs_variant(group))
    def test_generic_title_suffix_not_removed(self):
        [group]=accounts.grouped({"a":self.row("Show （Extended）")},"personal").values()
        self.assertIn("Extended",group["label"])
