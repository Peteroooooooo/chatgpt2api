import type { Account, PromoCampaign } from "@/lib/api";

export interface PromoStyle {
  kind: string;
  shortLabel: string;
  iconClass: string;
  pillClass: string;
  titleClass: string;
}

function isFreeCampaign(campaign: Pick<PromoCampaign, "id" | "title" | "discount_percentage" | "promotion_type_label">): boolean {
  if (campaign.discount_percentage === 100) return true;
  if (typeof campaign.discount_percentage === "number" && campaign.discount_percentage > 0 && campaign.discount_percentage < 100) {
    return false;
  }
  const text = `${campaign.id || ""} ${campaign.title || ""} ${campaign.promotion_type_label || ""}`.toLowerCase();
  if (text.includes("free") || text.includes("免费") || text.includes("100%")) return true;
  if (text.includes("off") || text.includes("discount") || text.includes("半价") || text.includes("折")) return false;
  return true;
}

export function getPromoStyle(campaign: Pick<PromoCampaign, "category" | "key" | "id" | "title" | "discount_percentage" | "promotion_type_label">): PromoStyle {
  const cat = (campaign.category || campaign.key || "other").toLowerCase();
  const free = isFreeCampaign(campaign);

  if (cat === "pro_lite") {
    return {
      kind: "pro_lite",
      shortLabel: "Pro 100",
      iconClass: "text-violet-600 dark:text-violet-400",
      pillClass: "bg-violet-50 text-violet-700 dark:bg-violet-500/15 dark:text-violet-300",
      titleClass: "text-violet-700 dark:text-violet-300",
    };
  }
  if (cat === "pro") {
    return {
      kind: "pro",
      shortLabel: "Pro",
      iconClass: "text-fuchsia-600 dark:text-fuchsia-400",
      pillClass: "bg-fuchsia-50 text-fuchsia-700 dark:bg-fuchsia-500/15 dark:text-fuchsia-300",
      titleClass: "text-fuchsia-700 dark:text-fuchsia-300",
    };
  }
  if (cat === "plus") {
    if (free) {
      return {
        kind: "plus_free",
        shortLabel: "Plus 免费",
        iconClass: "text-amber-500 dark:text-amber-400",
        pillClass: "bg-amber-50 text-amber-700 dark:bg-amber-500/15 dark:text-amber-300",
        titleClass: "text-amber-700 dark:text-amber-300",
      };
    }
    return {
      kind: "plus_discount",
      shortLabel: campaign.discount_percentage ? `Plus ${campaign.discount_percentage}% off` : "Plus 折扣",
      iconClass: "text-rose-500 dark:text-rose-400",
      pillClass: "bg-rose-50 text-rose-700 dark:bg-rose-500/15 dark:text-rose-300",
      titleClass: "text-rose-700 dark:text-rose-300",
    };
  }
  if (cat === "team") {
    if (free) {
      return {
        kind: "team_free",
        shortLabel: "Team 免费",
        iconClass: "text-sky-500 dark:text-sky-400",
        pillClass: "bg-sky-50 text-sky-700 dark:bg-sky-500/15 dark:text-sky-300",
        titleClass: "text-sky-700 dark:text-sky-300",
      };
    }
    return {
      kind: "team_discount",
      shortLabel: "Team 优惠",
      iconClass: "text-indigo-500 dark:text-indigo-400",
      pillClass: "bg-indigo-50 text-indigo-700 dark:bg-indigo-500/15 dark:text-indigo-300",
      titleClass: "text-indigo-700 dark:text-indigo-300",
    };
  }
  if (cat === "go") {
    if (free) {
      return {
        kind: "go_free",
        shortLabel: "Go 免费",
        iconClass: "text-emerald-600 dark:text-emerald-400",
        pillClass: "bg-emerald-50 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300",
        titleClass: "text-emerald-700 dark:text-emerald-300",
      };
    }
    return {
      kind: "go_discount",
      shortLabel: campaign.discount_percentage ? `Go ${campaign.discount_percentage}% off` : "Go 折扣",
      iconClass: "text-teal-600 dark:text-teal-400",
      pillClass: "bg-teal-50 text-teal-700 dark:bg-teal-500/15 dark:text-teal-300",
      titleClass: "text-teal-700 dark:text-teal-300",
    };
  }
  return {
    kind: "other",
    shortLabel: (campaign.category || campaign.key || "其他").toUpperCase(),
    iconClass: "text-orange-500 dark:text-orange-400",
    pillClass: "bg-orange-50 text-orange-700 dark:bg-orange-500/15 dark:text-orange-300",
    titleClass: "text-orange-700 dark:text-orange-300",
  };
}

export function getDisplayPromoCampaigns(account: Account): PromoCampaign[] {
  if (account.promo_campaigns && account.promo_campaigns.length > 0) {
    return account.promo_campaigns;
  }
  const fallback: PromoCampaign[] = [];
  if (account.has_pro_lite_promo) {
    fallback.push({
      key: "pro_lite",
      category: "pro_lite",
      id: account.pro_lite_promo_campaign_id || "",
      plan_name: "chatgptprolite",
      title: account.pro_lite_promo_title || "Pro 100 优惠",
    });
  }
  if (account.has_plus_promo) {
    fallback.push({
      key: "plus",
      category: "plus",
      id: "plus-1-month-free",
      plan_name: "chatgptplusplan",
      title: account.promo_title || "Plus 试用",
    });
  }
  if (account.has_team_promo) {
    fallback.push({
      key: "team",
      category: "team",
      id: account.team_promo_campaign_id || "team-1-month-free",
      plan_name: "chatgptteamplan",
      title: account.team_promo_title || "Team 试用",
    });
  }
  return fallback;
}
