DELETE FROM model_routes WHERE provider='kit';
UPDATE api_keys SET status='disabled' WHERE provider='kit' AND status='enabled';

UPDATE chats SET model='Auto' WHERE model='Qwen4 35B-A3B';
UPDATE user_settings SET model='Auto' WHERE model='Qwen4 35B-A3B';
DELETE FROM models WHERE id='Qwen4 35B-A3B';
