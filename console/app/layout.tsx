import type { Metadata } from "next";
import Link from "next/link";
import "./globals.css";

const description = "A payments system broken on purpose in 14 ways, an AI agent that investigates each outage with read-only tools, and an eval harness that grades every answer and every quote against ground truth.";

export const metadata: Metadata = {
  title: "Pagerless: an AI on-call engineer, graded",
  description,
  openGraph: { title: "Pagerless: an AI on-call engineer, graded", description, images: ["/og.png"], type: "website" },
  twitter: { card: "summary_large_image", title: "Pagerless: an AI on-call engineer, graded", description, images: ["/og.png"] },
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
            <Link href="/live/">Live</Link>
            <Link href="/play/">Play</Link>
            <Link href="/how/">How it works</Link>
            <a href="https://github.com/RahulGarg-1929/pagerless">Code</a>
          </nav>
        </header>
        <main id="main">{children}</main>
        <footer className="foot">
          Every incident on this site was recorded from the live lab. Only the Live page, connected to your own lab, changes anything.{" "}
          <a href="https://github.com/RahulGarg-1929/pagerless">Source on GitHub</a>
        </footer>
      </body>
    </html>
  );
}
