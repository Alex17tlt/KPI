import { sql } from 'drizzle-orm';
import { sqliteTable, text, integer, index, uniqueIndex } from 'drizzle-orm/sqlite-core';

export const accounts = sqliteTable('accounts', {
  id: text('id').primaryKey(),
  email: text('email').notNull().unique(),
  name: text('name').notNull(),
  role: text('role').notNull(),
  status: text('status').notNull(),
  recruiter: text('recruiter'),
  passwordHash: text('password_hash').notNull(),
  createdAt: integer('created_at').notNull(),
  updatedAt: integer('updated_at').notNull(),
  resetHash: text('reset_hash'),
  resetExpires: integer('reset_expires'),
}, t => [uniqueIndex('one_active_account_per_recruiter').on(t.recruiter).where(sql`${t.status} = 'active' AND ${t.role} = 'recruiter'`)]);

export const sessions = sqliteTable('sessions', {
  tokenHash: text('token_hash').primaryKey(),
  accountId: text('account_id').notNull().references(() => accounts.id, {onDelete:'cascade'}),
  csrf: text('csrf').notNull(),
  expires: integer('expires').notNull(),
  createdAt: integer('created_at').notNull(),
}, t => [index('sessions_by_account').on(t.accountId), index('sessions_expiry').on(t.expires)]);

export const limits = sqliteTable('rate_limits', {
  key: text('key').primaryKey(),
  count: integer('count').notNull(),
  expires: integer('expires').notNull(),
});

export const workspace = sqliteTable('workspace', {
  id: text('id').primaryKey(),
  payload: text('payload').notNull(),
  version: integer('version').notNull(),
  updatedAt: integer('updated_at').notNull(),
});

export const audit = sqliteTable('audit_log', {
  id: text('id').primaryKey(),
  accountId: text('account_id').notNull(),
  action: text('action').notNull(),
  resource: text('resource').notNull(),
  createdAt: integer('created_at').notNull(),
});
