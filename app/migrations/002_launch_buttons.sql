CREATE TABLE launch_buttons (
 user_id INTEGER NOT NULL REFERENCES users(id), message_id INTEGER NOT NULL,
 PRIMARY KEY(user_id,message_id)
);
