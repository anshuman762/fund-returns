/* PUBLIC values only. The anon (publishable) key is meant to be in the browser: it can only SELECT from
   calc.site_export, and row-level security allows nothing else. Never put a service-role key, DATABASE_URL or
   any password in this file. */
window.FR_CONFIG = {
  SUPABASE_URL: "https://YOUR-PROJECT-REF.supabase.co",
  SUPABASE_ANON_KEY: "YOUR-PUBLISHABLE-ANON-KEY"
};
