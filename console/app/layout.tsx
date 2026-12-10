import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

export const metadata: Metadata = {
  title: "Pagerless: an AI on-call engineer, graded",
  description: "A payments system broken on purpose, an agent that investigates each outage, and an eval harness that grades it against ground truth.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <a href="#main" className="skip">Skip to content</a>
        <header className="top">
          <Link href="/" className="brand">Pagerless</Link>
          <nav aria-label="Main">
            <Link href="/">Incidents</Link>
            <Link href="/evals/">Evals</Link>
            <Link href="/how/">How it works</Link>
            <a href="https://github.com/RahulGarg-1929/pagerless">Code</a>
          </nav>
        </header>
        <main id="main">{children}</main>
        <footer className="foot">Replay mode: every incident below was recorded from the live lab. Nothing on this site changes a real system.</footer>
      </body>
    </html>
  );
}
