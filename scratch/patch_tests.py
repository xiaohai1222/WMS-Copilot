import sys
path = '.agent-hub/bin/test_hub_scheduler.py'
with open(path, 'r', encoding='utf-8') as f:
    text = f.read()

text = text.replace(
    'self.assertEqual(info, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999})',
    'self.assertEqual(info, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})'
)
text = text.replace(
    'self.assertEqual(info2, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999})',
    'self.assertEqual(info2, {"over_threshold": False, "threshold": 0, "tokens_5h": 999999, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})'
)
text = text.replace(
    'self.assertEqual(info, {"over_threshold": False, "threshold": 100000, "tokens_5h": 100000})',
    'self.assertEqual(info, {"over_threshold": False, "threshold": 100000, "tokens_5h": 100000, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})'
)
text = text.replace(
    'self.assertEqual(info, {"over_threshold": True, "threshold": 100000, "tokens_5h": 100001})',
    'self.assertEqual(info, {"over_threshold": True, "threshold": 100000, "tokens_5h": 100001, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "yellow"})'
)
text = text.replace(
    'self.assertEqual(hub.get_auto_degrade_info("antigravity"), {"over_threshold": False, "threshold": 1000, "tokens_5h": 0})',
    'self.assertEqual(hub.get_auto_degrade_info("antigravity"), {"over_threshold": False, "threshold": 1000, "tokens_5h": 0, "remaining_pct": None, "mode": "token_threshold", "triggered_level": "green"})'
)

with open(path, 'w', encoding='utf-8') as f:
    f.write(text)
print('Successfully patched test_hub_scheduler.py')
