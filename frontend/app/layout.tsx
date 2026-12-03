import type { Metadata, Viewport } from "next";
import { Geist, Instrument_Serif, Roboto } from "next/font/google";
import { AppProviders } from "@/components/AppProviders";
import { GoogleAnalytics } from "@/components/GoogleAnalytics";
import { TooltipProvider } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import "./globals.css";

const roboto = Roboto({ subsets: ["latin"], variable: "--font-sans" });
const geist = Geist({ subsets: ["latin"], variable: "--font-geist" });
const display = Instrument_Serif({
  subsets: ["latin"],
  weight: "400",
  variable: "--font-display",
});

export const metadata: Metadata = {
  title: "Conduence | Mobile",
  description: "Discover prediction markets on Conduence.",
  manifest: "/manifest.webmanifest",
  appleWebApp: {
    capable: true,
    title: "Conduence",
    statusBarStyle: "default",
  },
  icons: {
    // SVG follows system/browser light|dark theme. PNGs are fallbacks for older clients.
    // Naming: favicon-dark = black mark (for light UI); favicon-light = white mark (for dark UI).
    icon: [
      { url: "/favicon.svg", type: "image/svg+xml" },
      {
        url: "/favicon-dark.png",
        type: "image/png",
        media: "(prefers-color-scheme: light)",
      },
      {
        url: "/favicon-light.png",
        type: "image/png",
        media: "(prefers-color-scheme: dark)",
      },
    ],
    apple: [
      {
        url: "/favicon-dark.png",
        media: "(prefers-color-scheme: light)",
      },
      {
        url: "/favicon-light.png",
        media: "(prefers-color-scheme: dark)",
      },
    ],
  },
};

export const viewport: Viewport = {
  themeColor: "#F3F7FA",
  width: "device-width",
  initialScale: 1,
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      className={cn(
        "font-sans layout-desktop",
        roboto.variable,
        geist.variable,
        display.variable,
      )}
      suppressHydrationWarning
    >
      <body className="layout-desktop" suppressHydrationWarning>
        <TooltipProvider>
          <AppProviders>{children}</AppProviders>
        </TooltipProvider>
        <GoogleAnalytics />
      </body>
    </html>
  );
}
