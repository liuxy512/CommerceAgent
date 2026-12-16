CREATE TABLE IF NOT EXISTS orders(
 id TEXT PRIMARY KEY,user_id TEXT NOT NULL, placed_at TEXT NOT NULL, delivered_at TEXT NOT NULL,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_lines(
 id TEXT PRIMARY KEY,order_id TEXT NOT NULL REFERENCES orders(id),sku TEXT NOT NULL,
 category TEXT NOT NULL,paid_cents INTEGER NOT NULL CHECK(paid_cents>=0),version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS inventory(
 sku TEXT PRIMARY KEY,available INTEGER NOT NULL CHECK(available>=0));
CREATE TABLE IF NOT EXISTS policies(
 id TEXT PRIMARY KEY,kind TEXT NOT NULL CHECK(kind IN ('return','exchange')),valid_from DATE NOT NULL,valid_to DATE NOT NULL,
 days INTEGER NOT NULL,body TEXT NOT NULL,CHECK(valid_from<valid_to));
CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY,user_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals(
 id TEXT PRIMARY KEY,thread_id TEXT NOT NULL REFERENCES threads(id),line_id TEXT NOT NULL REFERENCES order_lines(id),
 payload TEXT NOT NULL,digest TEXT NOT NULL,expires INTEGER NOT NULL,state TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_draft ON proposals(thread_id) WHERE state='waiting';
CREATE TABLE IF NOT EXISTS approvals(
 proposal_id TEXT PRIMARY KEY REFERENCES proposals(id),user_id TEXT NOT NULL,digest TEXT NOT NULL,
 decision TEXT NOT NULL CHECK(decision IN ('approve','reject')),at_time INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS requests(
 id TEXT PRIMARY KEY,line_id TEXT NOT NULL REFERENCES order_lines(id),proposal_id TEXT UNIQUE NOT NULL REFERENCES proposals(id),
 kind TEXT NOT NULL,amount_cents INTEGER NOT NULL CHECK(amount_cents>=0),target_sku TEXT,status TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON requests(line_id) WHERE status IN ('pending','approved','processing');
CREATE TABLE IF NOT EXISTS tickets(
 id TEXT PRIMARY KEY,line_id TEXT NOT NULL REFERENCES order_lines(id),proposal_id TEXT UNIQUE NOT NULL REFERENCES proposals(id),
 reason TEXT NOT NULL,status TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_open ON tickets(line_id) WHERE status='open';
CREATE TABLE IF NOT EXISTS events(
 id TEXT PRIMARY KEY,proposal_id TEXT NOT NULL REFERENCES proposals(id),action TEXT NOT NULL,at_time INTEGER NOT NULL);
