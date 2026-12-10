# 数据库基础速记：主键、外键与 JOIN

结合 Margin 项目的 `users` 表和 `sessions` 表（见 `src/margin/models.py`、`src/margin/auth.py`），用最直白的方式记住这几个核心概念。

---

## 一、先看两张真实长相的表

**`users` 表（用户花名册）**

| `id`（主键） | `username`（唯一） | `password_hash` | `created_at` |
|---|---|---|---|
| **1** | `dev` | `$argon2id$...` | 2026-10-05 |
| **2** | `alice` | `$argon2id$...` | 2026-10-22 |

**`sessions` 表（登录通行证花名册）**

| `id`（主键） | `user_id`（外键 → `users.id`） | `token_hash`（唯一） | `expires_at` |
|---|---|---|---|
| 101 | **2** | `a3f9c2...` | 2026-10-29 |
| 102 | **2** | `8b1e4d...` | 2026-10-30 |
| 103 | **1** | `5d7a01...` | 2026-10-28 |

> 同一用户可以在多台设备登录，所以 `sessions` 里可以有多行的 `user_id` 都是 `2`。

---

## 二、主键与外键

### 1. 主键（Primary Key）
* **绝对唯一 + 不能为空**，就像身份证号（两张表的主键都是自增 `id`）。

### 2. 外键（Foreign Key）
* 外键列里存的**不是一整张表**，只是一个**指向另一张表主键的普通值**（例如 `sessions.user_id` 存的就是整数 `2`）。
* 和普通整数列的区别在于，**数据库会在建表后强制替你守两条规矩**：
  1. **防瞎填**：插入不存在的 `user_id`（比如 `999`）直接报错拒绝。
  2. **联动删除（`ON DELETE CASCADE`）**：删掉 `users` 里 `id = 2` 时，数据库自动把 `sessions` 里所有 `user_id = 2` 的行一起清掉。

### 3. 原始 SQL 示例（含逐词翻译）

```sql
-- ① 建表并声明外键与联动规则
CREATE TABLE sessions (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    --         整数     不能为空  引用 users 表的 id   那边删除时这边联动删除
    token_hash TEXT UNIQUE NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

-- ② 插入：直接填 users.id 这个整数
INSERT INTO sessions (user_id, token_hash, expires_at)
VALUES (2, 'a3f9c2...', now() + interval '7 days');   -- ✅ users 里有 id=2，成功

INSERT INTO sessions (user_id, token_hash, expires_at)
VALUES (999, 'xxx...', now() + interval '7 days');    -- ❌ 报错！users 里没有 id=999

-- ③ 联动删除：只删 users 里的 1 行
DELETE FROM users WHERE id = 2;
-- 👉 数据库自动把 sessions 里 user_id = 2 的 101、102 两行一并删掉
```

*(MySQL 里习惯把外键写在建表最后一行 `FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE`，PostgreSQL 允许直接简写在列后面，含义完全一样。)*

---

## 三、JOIN 连表查询

### 1. 为什么要用 JOIN？
在验证登录态时（`auth.py` 的 `resolve_session`），我们需要返回 `CurrentUser(id, username)`。但 `sessions` 表里只有 `user_id`，**没有 `username`**，所以必须连上 `users` 表把 `users.username` 一起取出来：

```sql
SELECT sessions.id, sessions.expires_at, users.id, users.username
FROM sessions
JOIN users ON users.id = sessions.user_id
WHERE sessions.token_hash = 'a3f9c2...';
```

### 2. 怎么理解 JOIN？（等价于两层 `for` 循环）
把两张表当成两个二维数组，`A JOIN B ON A.x = B.y` 在结果上 **100% 等价于**：

```python
for row_a in A:
    for row_b in B:
        if row_a.x == row_b.y:
            # 左右横向拼成一条更宽的新行，再按 SELECT 挑出需要的列
            output.append(row_a + row_b)
```

*(数据库底层会用索引或哈希加速，但最终算出来的结果和这两层循环一模一样。)*

### 3. 两个容易误会的点
* **没有外键也能 JOIN**：外键是建表时的约束，JOIN 只是查询时的配对；只要两张表有能对上的列就能 JOIN，只是业务里 90% 的情况恰好顺着外键配对。
* **连接的列不唯一会导致行数翻倍（重复）**：
  * **至少一边唯一（常见且安全）**：
    * *多对一*：`sessions JOIN users ON sessions.user_id = users.id`（右边 `users.id` 唯一），左边每行最多配上 1 行，不会膨胀。
    * *一对多*：`users JOIN sessions ON users.id = sessions.user_id`（`alice` 1 行配 2 条 session），结果变成 2 行，`'alice'` 会出现两次——适合展开列表或统计次数。
  * **两边都不唯一（多对多直接 JOIN，要极力避免）**：比如把“一个人 10 道题”和“一个人 3 台设备”直接按 `user_id` JOIN，会拼出 `10 × 3 = 30` 行无意义组合（此时顺手 `SUM/COUNT` 全错）。正确做法是**先各自 `GROUP BY` 聚合唯一后再 JOIN**，或像 `runs.py` 的 `get_run` 那样**拆成多条简单 SQL 查出来在代码里组装**。
