"""Sample diffs / sources with known bugs for tests (data only, never executed)."""

NULL_SAFETY_DIFF = """@@ -10,6 +10,9 @@ def show_user(request, user_id):
     user = repo.find_user(user_id)
-    name = user.name if user else "anon"
+    name = user.profile.display_name
     return render(name)
"""

SQLI_DIFF = """@@ -1,4 +1,6 @@
 def find(db, name):
-    return db.execute("SELECT * FROM users WHERE name = %s", (name,))
+    q = f"SELECT * FROM users WHERE name = '{name}'"
+    return db.execute(q)
"""

N_PLUS_ONE_DIFF = """@@ -5,3 +5,6 @@ def list_orders(session):
     orders = session.query(Order).all()
+    for o in orders:
+        o.items = session.query(Item).filter_by(order_id=o.id).all()
     return orders
"""

MISSING_AUTHZ_DIFF = """@@ -20,3 +20,7 @@
 @router.get("/orders/{id}")
 def get_order(id: int):
     return db.get(Order, id)
+
+@router.delete("/orders/{id}")
+def delete_order(id: int):
+    db.delete(db.get(Order, id))
"""

TRANSACTION_DIFF = """@@ -3,4 +3,7 @@ def transfer(db, a, b, amt):
+    db.execute("UPDATE acct SET bal = bal - %s WHERE id=%s", (amt, a))
+    db.commit()
+    db.execute("UPDATE acct SET bal = bal + %s WHERE id=%s", (amt, b))
+    db.commit()
"""

# Bug exists on a context line; the diff only touches an unrelated line.
PREEXISTING_DIFF = """@@ -1,5 +1,5 @@
 def avg(xs):
     return sum(xs) / len(xs)
-# old comment
+# new comment
 def other(): pass
"""

FORMATTING_ONLY_DIFF = """@@ -1,3 +1,3 @@
-def f(a,b):
-    return a+b
+def f(a, b):
+    return a + b
"""
