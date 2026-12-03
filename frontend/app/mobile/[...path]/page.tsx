import { LiveMobileScreen } from "@/components/mobile/LiveMobileScreen";

export default async function MobileSubpage({ params }: { params: Promise<{ path: string[] }> }) {
  const { path } = await params;
  return <LiveMobileScreen path={path} />;
}
