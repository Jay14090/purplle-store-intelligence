import sys
sys.path.insert(0, "/app")
from shared.database import connect
conn = connect()

print("=== Events by store ===")
for r in conn.execute("SELECT store_id, COUNT(*) AS n FROM events GROUP BY store_id ORDER BY store_id").fetchall():
    print(dict(r))

print()
print("=== Entries fired per store ===")
for r in conn.execute("SELECT store_id, COUNT(*) AS entries FROM events WHERE type='com.purplle.store.person.entered.v1' GROUP BY store_id").fetchall():
    print(dict(r))

print()
print("=== Top zones per store ===")
for r in conn.execute("SELECT store_id, camera_id, zone_id, COUNT(*) AS visits FROM events WHERE type='com.purplle.store.zone.entered.v1' GROUP BY store_id, camera_id, zone_id ORDER BY visits DESC LIMIT 10").fetchall():
    print(dict(r))
