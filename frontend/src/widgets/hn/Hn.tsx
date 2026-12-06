import type { HnStory } from "@/api/schemas";
import { timeAgo } from "@/lib/format";
import { externalLinkProps } from "@/lib/openExternal";
import { Tooltip } from "@/ui";
import { useNow } from "../clock";
import type { WidgetProps } from "../types";
import styles from "./Hn.module.css";

/** `posted_at` as "12 min ago"; a leaf so only this text re-renders on the 1 s tick. Nothing when the time is null. */
function PostedAge({ postedAt }: { postedAt: string | null }) {
  const now = useNow();
  if (postedAt === null) return null;
  return (
    <>
      {" · "}
      <span className="mono">{timeAgo(postedAt, now)}</span>
    </>
  );
}

const plural = (n: number, one: string, many: string): string => `${String(n)} ${n === 1 ? one : many}`;

function Story({ story }: { story: HnStory }) {
  const titleLink = externalLinkProps(story.url);
  const discussLink = externalLinkProps(story.hn_url);
  const title =
    titleLink === null ? (
      <span className={styles["title"]}>{story.title}</span>
    ) : (
      <a {...titleLink} className={styles["title"]}>
        {story.title}
      </a>
    );
  return (
    <li className={styles["story"]}>
      <span className={`mono ${styles["rank"] ?? ""}`}>{story.rank}</span>
      <div className={styles["main"]}>
        {story.description === "" || titleLink === null ? (
          title
        ) : (
          <Tooltip content={story.description}>{title}</Tooltip>
        )}
        <p className={styles["meta"]}>
          {story.domain} · <span className="mono">{plural(story.score, "point", "points")}</span> ·{" "}
          <span className="mono">{plural(story.comments, "comment", "comments")}</span>
          <PostedAge postedAt={story.posted_at} />
          {discussLink !== null && (
            <>
              {" · "}
              <a {...discussLink} className={styles["discuss"]} aria-label={`Discuss: ${story.title}`}>
                discuss
              </a>
            </>
          )}
        </p>
      </div>
    </li>
  );
}

/** The Hacker News body: V1's stories, a rank, the title link, a meta line and a "discuss" link. */
export function HnBody({ source }: WidgetProps<"hn">) {
  const { stories } = source.data;
  if (stories.length === 0) return <p className={styles["empty"]}>No stories right now</p>;
  return (
    <ol className={styles["list"]} aria-label="Top stories">
      {stories.map((story) => (
        <Story key={story.id} story={story} />
      ))}
    </ol>
  );
}
