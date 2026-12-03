import type { Metadata } from "next";
import { PricingPage } from "@/components/pricing/PricingPage";

export const metadata: Metadata = {
  title: "Pricing · Conduence",
};

export default function PricingRoute() {
  return <PricingPage />;
}
