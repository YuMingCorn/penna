/** Persistent, clickable Workspace Trust downgrade banner shown when untrusted restriction strips allow rules or clamps modes. */

import React from "react";
import { ShieldAlert } from "lucide-react";
import type { TrustDowngradeInfo } from "../../types";

export interface TrustDowngradeBannerProps {
  downgrade: TrustDowngradeInfo | null | undefined;
  onOpenTrustModal?: () => void;
}

export function formatTrustDowngradeSummary(downgrade: TrustDowngradeInfo): string {
  if (downgrade.reason.trim()) {
    return downgrade.reason.trim();
  }
  const parts: string[] = [];
  if (downgrade.strippedProjectRules > 0) {
    parts.push(`已忽略 ${downgrade.strippedProjectRules} 條專案 permissions.allow 規則`);
  }
  if (downgrade.clampedDefaultMode) {
    parts.push(`已將專案預設模式 ${downgrade.clampedDefaultMode} 降級為 default`);
  }
  if (downgrade.clampedSessionMode) {
    parts.push(`已將對話先前模式 ${downgrade.clampedSessionMode} 降級為 default`);
  }
  return parts.length > 0
    ? `${parts.join("；")}（工作區尚未受信任，因此需要手動核准）`
    : "工作區尚未受信任，部分專案權限設定已降級為 default";
}

export const TrustDowngradeBanner: React.FC<TrustDowngradeBannerProps> = ({
  downgrade,
  onOpenTrustModal,
}) => {
  if (!downgrade || !downgrade.restricted || !downgrade.downgraded) {
    return null;
  }

  const summary = formatTrustDowngradeSummary(downgrade);

  return (
    <button
      type="button"
      className="trust-downgrade-banner"
      onClick={() => onOpenTrustModal?.()}
      aria-label="權限已降級，點擊開啟工作區信任設定"
    >
      <span className="trust-downgrade-banner-left">
        <ShieldAlert size={14} color="var(--amber)" style={{ flexShrink: 0 }} />
        <span>
          <strong>權限已降級</strong> · {summary}
        </span>
      </span>
      <span className="trust-downgrade-banner-cta">信任工作區並啟用</span>
    </button>
  );
};
