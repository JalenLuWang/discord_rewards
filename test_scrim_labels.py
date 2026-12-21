import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
from scrim_schedule import event_title, event_kind, reminder_text, reminder_attendance, google_link, ics


class EventLabelTests(unittest.TestCase):
    def row(self, fmt, opponent):
        now = datetime(2026,12,7,22,0,tzinfo=timezone.utc)
        return dict(format=fmt, opponent=opponent, starts_at=now,
                    updated_at=now, duration=60, guild_id=1, id=8)

    def test_regular_scrims(self):
        for fmt in ("BO3", "BO5"):
            row = self.row(fmt,"Bobvrs")
            self.assertEqual(event_title(row),"KillSwitch vs. Bobvrs")
            self.assertEqual(event_kind(row),"Scrim")
            self.assertIn("Scrim today!",reminder_text(row,"morning"))

    def test_coaching(self):
        for opponent in ("Cuffy", "Coaching with Cuffy"):
            row = self.row("Coaching",opponent)
            self.assertEqual(event_title(row),"Coaching with Cuffy")
            self.assertIn("Coaching today!",reminder_text(row,"morning"))
            self.assertIn("Coaching starting shortly!",reminder_text(row,"final"))
            self.assertNotIn("vs.",reminder_text(row,"morning"))

    def test_coaching_unspecified(self):
        for name in ("", "TBD", "Coaching"):
            self.assertEqual(event_title(self.row("Coaching",name)),"Coaching")

    def test_mrc(self):
        for name in ("TBD","MRC","Opponent"):
            row = self.row("MRC",name)
            self.assertEqual(event_title(row),"MRC")
            self.assertIn("MRC today!",reminder_text(row,"morning"))
            self.assertIn("MRC starting shortly!",reminder_text(row,"final"))
            self.assertNotIn("vs.",reminder_text(row,"final"))

    def test_reminder_details_and_mentions(self):
        for fmt in ("BO3","BO5","MRC","Coaching"):
            row = self.row(fmt,"Cuffy")
            morning = reminder_text(row,"morning")
            final = reminder_text(row,"final")
            self.assertTrue(morning.startswith("@everyone "))
            self.assertNotIn("@everyone",final)
            for text in (morning,final):
                self.assertIn("**Start:**",text)
                self.assertIn(f"**Format:** {fmt} • 60 minutes",text)

    def test_reminder_attendance_names_and_empty_groups(self):
        responses = [{"user_id":23,"answer":"maybe"},{"user_id":22,"answer":"yes"},{"user_id":24,"answer":"yes"}]
        fields = reminder_attendance(responses).fields
        self.assertEqual([(f.name,f.value) for f in fields],
                         [("✅ Going (2)","<@22>, <@24>"),("❔ Tentative (1)","<@23>"),("❌ Not free (0)","None")])
        # Even a server much larger than this team fits Discord's field limits.
        large = reminder_attendance([{"user_id":100000000000000000+i,"answer":"yes"} for i in range(100)])
        self.assertLessEqual(len(large.fields[0].value),1024)
        self.assertIn("more",large.fields[0].value)
        self.assertEqual(large.fields[0].name,"✅ Going (100)")

    def test_calendar_titles_and_stable_event_ids(self):
        for fmt, name, title in (("BO5","Bobvrs","KillSwitch vs. Bobvrs"),
                                  ("MRC","TBD","MRC"),
                                  ("Coaching","Coaching with Cuffy","Coaching with Cuffy")):
            row = self.row(fmt,name)
            self.assertEqual(parse_qs(urlparse(google_link(row)).query)["text"],[title])
            feed = ics([row]).decode()
            self.assertIn("SUMMARY:"+title+"\r\n",feed)
            self.assertIn("UID:scrim-1-8@discord-rewards",feed)

if __name__ == "__main__":
    unittest.main()
