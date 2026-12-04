# Exercise names across apps. Jefit says "Dumbbell Bench Press", Hevy "Bench Press (Dumbbell)": the same lift, so Hevy
# sets are stored under the name the person's history already uses, and progress charts and records run on unbroken.
# Order of precedence: the person's own choice on the Setup page (kv 'exercise_names'), then the curated list below,
# then the same words in any order. A name is only mapped onto one that already exists in that person's data, so a friend
# who only ever used Hevy keeps Hevy's names.
import re

from . import db

# Hevy title -> Jefit name, for lifts whose words differ between the two apps.
CURATED = {
    'Triceps Rope Pushdown': 'Cable Tricep Pushdown (Rope)',
    'Lat Pulldown (Cable)': 'Cable Lat Pulldown (Wide Grip)',
    'Lat Pulldown - Wide Grip (Cable)': 'Cable Lat Pulldown (Wide Grip)',
    'Lat Pulldown - Close Grip (Cable)': 'Cable V Bar Pulldown',
    'Rear Delt Reverse Fly (Machine)': 'Machine Reverse Fly',
    'Rear Delt Reverse Fly (Dumbbell)': 'Dumbbell Bent-Over Reverse Fly',
    'Chest Fly (Machine)': 'Machine Fly',
    'Butterfly (Pec Deck)': 'Machine Fly',
    'Crunch (Machine)': 'Machine Ab Crunch',
    'Seated Cable Row - V Grip (Cable)': 'Cable Seated Row',
    'Seated Cable Row - Bar Grip': 'Cable Seated Row',
    'Standing Military Press (Barbell)': 'Barbell Military Press',
    'Overhead Press (Barbell)': 'Barbell Military Press',
    'Bicep Curl (Dumbbell)': 'Dumbbell Seated Bicep Curl',
    'Lying Leg Curl (Machine)': 'Machine Leg Curl (Prone)',
    'Seated Leg Curl (Machine)': 'Seated Leg Curl',
    'Straight Arm Lat Pulldown (Cable)': 'Cable Shoulder Extension',
    'Rope Straight Arm Pulldown': 'Cable Shoulder Extension',
    'Dumbbell Row': 'Dumbbell One-Arm Row',
    'Chest Fly (Dumbbell)': 'Dumbbell Fly',
    'Incline Chest Fly (Dumbbell)': 'Dumbbell Incline Fly',
    'Shoulder Press (Dumbbell)': 'Dumbbell Seated Shoulder Press',
    'Seated Overhead Press (Dumbbell)': 'Dumbbell Seated Shoulder Press',
    'Single Leg Standing Calf Raise': 'Single-Leg Calf Raise',
    'Seated Shoulder Press (Machine)': 'Machine Shoulder Press',
    'Overhead Triceps Extension (Cable)': 'Cable Rope Overhead Tricep Extension',
    'Romanian Deadlift (Barbell)': 'Romanian Deadlift',
    'Face Pull': 'Cable Face Pull',
    'Lying Leg Raise': 'Leg Raise',
    'Russian Twist (Weighted)': 'Russian Twist',
    'Russian Twist (Bodyweight)': 'Russian Twist',
    'Bicep Curl (Barbell)': 'Barbell Curl',
    'EZ Bar Biceps Curl': 'EZ Bar Curl',
    'Hammer Curl (Dumbbell)': 'Alternate Hammer Curl',
    'Triceps Kickback (Dumbbell)': 'Tricep Dumbbell Kickback',
    'Pullover (Dumbbell)': 'Bent Arm Dumbbell Pullover',
    'Back Extension (Hyperextension)': 'Back Extensions - Hyperextensions',
    'Triceps Dip': 'Dip',
    'Chest Press (Machine)': 'Bench Press Machine',
    'Standing Calf Raise (Machine)': 'Standing Calf Raises',
    'Iso-Lateral Row (Machine)': 'Leverage Machine Iso Row',
    'Glute Bridge': 'Bridge',
}

_SAME = {'biceps': 'bicep', 'triceps': 'tricep', 'raises': 'raise', 'ups': 'up', 'rows': 'row', 'curls': 'curl',
         'extensions': 'extension', 'crunches': 'crunch', 'flys': 'fly', 'flyes': 'fly', 'db': 'dumbbell', 'bb': 'barbell',
         'pulldowns': 'pulldown', 'presses': 'press', 'lunges': 'lunge', 'squats': 'squat'}
_SKIP = {'the', 'with', 'on', 'to', 'of', 'a', 'and'}


def words(name):
    """The words of a name, in any order: "Bench Press (Dumbbell)" and "Dumbbell Bench Press" give the same set."""
    ws = re.sub(r'[^a-z0-9]+', ' ', (name or '').lower()).split()
    return frozenset(_SAME.get(w, w) for w in ws if w not in _SKIP)


def choices():
    """The person's own choices from the Setup page: {Hevy name: name to count it as ('' = keep Hevy's name)}."""
    return db.kv_get('exercise_names', {}) or {}


def resolver(con):
    """A function from an incoming exercise name to the name it's stored under, for the current person's database."""
    chosen = choices()
    known = {}
    for r in con.execute("SELECT exercise, COUNT(*) AS n FROM sets WHERE COALESCE(source, '') NOT IN ('hevy') "
                         'GROUP BY exercise ORDER BY n'):
        known[r['exercise']] = r['n']
    by_words = {}
    for name in known:  # ordered by sets, so the most used name wins when two share their words
        by_words[words(name)] = name

    def resolve(title):
        title = re.sub(r'\s+', ' ', title or '').strip()
        if title in chosen:
            return chosen[title] or title
        if CURATED.get(title) in known:
            return CURATED[title]
        return by_words.get(words(title), title)
    return resolve
