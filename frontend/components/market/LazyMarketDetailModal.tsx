"use client";

import dynamic from "next/dynamic";
import type { ComponentProps } from "react";
import type { MarketDetailModal as MarketDetailModalComponent } from "./MarketDetailModal";

type Props = ComponentProps<typeof MarketDetailModalComponent>;

const LoadedMarketDetailModal = dynamic(
  () => import("./MarketDetailModal").then((module) => module.MarketDetailModal),
  {
    ssr: false,
    loading: () => <p className="market-detail__loading" role="status">Opening market details…</p>,
  },
);

export function LazyMarketDetailModal(props: Props) {
  if (!props.market) return null;
  return <LoadedMarketDetailModal {...props} />;
}
