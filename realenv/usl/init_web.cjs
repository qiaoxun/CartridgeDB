/* One-shot idempotent bootstrap for usl-web Prisma schema and built-in seed users.
 *
 * Uses `prisma migrate diff --from-empty --to-schema prisma --script` instead of
 * `prisma migrate deploy` because migration 20260917090000_document_storage_lifecycle
 * contains a one-time PL/pgSQL DO $$ block, LOCK TABLE, and constraint triggers that
 * SQLiteAnything intentionally does not silently fake.
 */
"use strict";

const { execSync } = require("node:child_process");
const { Client } = require("/app/node_modules/pg");

async function main() {
  const url = process.env.DATABASE_URL;
  if (!url) {
    throw new Error("DATABASE_URL is required");
  }
  const client = new Client({ connectionString: url });
  await client.connect();
  try {
    const check = await client.query(
      "SELECT table_name FROM information_schema.tables " +
        "WHERE table_schema = 'public' AND table_name = 'users'"
    );
    if (check.rowCount === 0) {
      const ddl = execSync(
        "npx prisma migrate diff --from-empty --to-schema prisma --script",
        { encoding: "utf8" }
      );
      await client.query(ddl);
      console.log("Applied Prisma schema DDL to usl-web.");
    } else {
      console.log("Prisma schema already initialized in usl-web; skipping DDL.");
    }
  } finally {
    await client.end();
  }
  execSync("npx prisma db seed", { stdio: "inherit" });
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
