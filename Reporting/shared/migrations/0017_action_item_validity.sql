-- Migration 0017: action item validity classification
-- validity: AI or human classification of whether this is a real action item
--   NULL      = not yet evaluated (shows in main tracker — no regression)
--   'yes'     = confirmed real action item (AI or user accepted)
--   'uncertain'= ambiguous — hidden from main tracker, surfaced in Review tab
--   'no'      = noise/notice/heading — hidden everywhere, retained for audit

ALTER TABLE meeting_action_item ADD COLUMN validity TEXT;
