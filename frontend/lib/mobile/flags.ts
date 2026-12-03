/** Defaults for decisions listed under “Still open” in the product spec. */
export const MOBILE_FLAGS = {
  allowSideFlip: true,
  allowLimitEntry: true,
  showEstimatedProbability: true,
  notificationPlaceAction: "best" as "best" | "all",
  undoSeconds: 3,
  allowSlEditAfterEntry: false,
} as const;
