// Site settings. All of these are safe to publish: the Supabase anon key is limited by the
// database's row-level security, and the Last.fm key here is a public client ID.
// Leave supabaseUrl empty to run the site on built-in sample listings.
window.SLC_CONFIG = {
  siteName: "Music in SLC",
  supabaseUrl: "https://bamrbmxakgdhczzcprzt.supabase.co",
  // Project Settings > API Keys > Legacy > anon public (safe to publish; row-level security limits it)
  supabaseAnonKey: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImJhbXJibXhha2dkaGN6emNwcnp0Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3OTI0NDM2NTQsImV4cCI6MjEwODAxOTY1NH0.eiPXcfVrMY0aYxWKKSgXiLmoEibeyllXtM3Q9X6FWIo",
  lastfmApiKey: "fea91d4cdab342fa59ad27174d84c8d6",         // last.fm/api/account/create (free)
  // The weekly email signup. Turn on after running supabase/migrations/013_weekly_email_signups.sql
  // and choosing the service that sends the email (name it on the privacy page first).
  weeklyEmail: false,
  // Adds a box for typing the emailed sign-in code. Turn on after the Supabase "Magic Link" and "Confirm signup"
  // email templates include {{ .Token }}; until then no email has a code in it.
  emailCode: false,
  inboxAddress: "musicinslc@gmail.com",
  // Google Analytics 4 measurement ID (G-XXXXXXXXXX). Leave empty to turn analytics off.
  gaMeasurementId: "G-3P13JG6X1J",
};
