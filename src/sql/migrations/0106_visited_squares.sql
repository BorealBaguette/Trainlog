-- The squares of the world each user's public trips went to (src/visited_squares.py), filled in
-- when they are first asked for. `trips` and `changed` tell whether the user's trips are still the same.
CREATE TABLE IF NOT EXISTS visited_squares (
    user_id INTEGER PRIMARY KEY,
    trips INTEGER NOT NULL,
    changed TIMESTAMP,
    ground INTEGER[] NOT NULL,
    air INTEGER[] NOT NULL
);
