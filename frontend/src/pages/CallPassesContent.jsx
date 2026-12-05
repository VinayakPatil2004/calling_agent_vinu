import React from "react";
import { NotIntegratedView } from "../components/ui/ConsolePrimitives";

export default function CallPassesContent() {
  return (
    <NotIntegratedView
      moduleName="Call Passes & Subscriptions"
      missingEndpoints={[
        "GET /api/admin/passes",
        "POST /api/admin/passes",
        "PATCH /api/admin/passes/{pass_id}",
      ]}
      existingAlternative="Fare slabs and pass concession rules are available read-only under Bus Routes & Map (/admin/transit-map-admin)."
    />
  );
}
