import { type Flow, type FlowGroup, type FlowSecond, addSeconds, emptyFlow } from "@/lib/flow";

/** The seconds a page holds and where its playhead is, in the server's time: the page's own
 * clock is only used for how long it has been since the server said what time it was. */
export class FlowFeed {
  private seconds: Flow = emptyFlow();
  private offset = 0;
  private held: number | null = 0;

  /** Plays on from `behindS` seconds before `now`, the server's time. */
  begin(now: string, behindS: number): void {
    this.offset = Date.parse(now) - behindS * 1000 - Date.now();
    this.held = null;
  }

  /** Plays, or stands, at a moment of the server's time: a replay. */
  seek(at: number, playing: boolean): void {
    this.offset = at - Date.now();
    this.held = playing ? null : at;
  }

  /** Stands still where it is: Pause, and a stream that ended. */
  freeze(): void {
    this.held ??= this.playhead();
  }

  get flow(): Flow {
    return this.seconds;
  }

  get playing(): boolean {
    return this.held === null;
  }

  playhead(): number {
    return this.held ?? Date.now() + this.offset;
  }

  add(seconds: FlowSecond[]): void {
    this.seconds = addSeconds(this.seconds, seconds, this.playhead());
  }

  /** This feed with only the events `keep` says, at the same playhead. */
  only(keep: (g: FlowGroup) => boolean): FlowFeed {
    return new Filtered(this, keep);
  }
}

class Filtered extends FlowFeed {
  private of: Flow | null = null;
  private kept: Flow = emptyFlow();

  constructor(
    private feed: FlowFeed,
    private keep: (g: FlowGroup) => boolean,
  ) {
    super();
  }

  override get flow(): Flow {
    if (this.of !== this.feed.flow) {
      this.of = this.feed.flow;
      this.kept = new Map(
        [...this.of].map(([t, s]) => [t, { ...s, groups: s.groups.filter(this.keep) }]),
      );
    }
    return this.kept;
  }

  override get playing(): boolean {
    return this.feed.playing;
  }

  override playhead(): number {
    return this.feed.playhead();
  }
}
