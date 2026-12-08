import sqlite3
for mode in ["plain", "secure_delete", "vacuum"]:
    c = sqlite3.connect(":memory:")
    if mode == "secure_delete": c.execute("PRAGMA secure_delete=ON")
    c.execute("create table p(id integer primary key, name text, dx text)")
    for i in range(200): c.execute("insert into p(name,dx) values(?,?)", (f"Person{i} Surname", "x"*50))
    c.execute("update p set name='[erased]' where id=7")
    c.execute("delete from p where id=8"); c.commit()
    if mode == "vacuum": c.execute("VACUUM")
    b = c.serialize()
    print(mode, b"Person6 Surname" in b, b"Person7 Surname" in b, b"Person8 Surname" in b, len(b))
