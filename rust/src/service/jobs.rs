//! Run-slot acquisition, per-card queueing, and job cleanup.
//!
//! Mirrors `belphegor/jobs.py`: a bounded semaphore of agent slots, one worker
//! thread per card queue (exiting after a ~5s idle poll), and a claimed set so
//! queue inspection can tell "waiting" from "running".

use std::collections::{HashMap, HashSet, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::repository::board_ops::{self, Board, Comment};

const IDLE_POLL: Duration = Duration::from_secs(5);

/// Raised/returned when the bridge is shutting down before a slot is acquired.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ShuttingDown;

/// Why a slot could not be acquired.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AcquireError {
    ShuttingDown,
    Board(String),
}

impl From<AcquireError> for String {
    fn from(value: AcquireError) -> Self {
        match value {
            AcquireError::ShuttingDown => "shutting down".to_string(),
            AcquireError::Board(err) => err,
        }
    }
}

#[derive(Default)]
struct Queue {
    items: Mutex<VecDeque<()>>,
    cond: Condvar,
}

impl Queue {
    fn is_empty(&self) -> bool {
        self.items.lock().unwrap().is_empty()
    }

    fn push(&self) {
        self.items.lock().unwrap().push_back(());
        self.cond.notify_one();
    }

    fn clear(&self) -> bool {
        let mut items = self.items.lock().unwrap();
        let removed = !items.is_empty();
        items.clear();
        removed
    }
}

struct QueueState {
    queues: HashMap<String, Arc<Queue>>,
    claimed: HashSet<String>,
}

type Handler = Arc<dyn Fn(&str) + Send + Sync>;

struct WorkerShared {
    state: Mutex<QueueState>,
    handler: Mutex<Option<Handler>>,
    shutdown: Arc<AtomicBool>,
}

/// Slot/queue manager shared by the runner and the API layer.
pub struct JobManager {
    capacity: usize,
    slots: Mutex<usize>,
    slot_cv: Condvar,
    shared: Arc<WorkerShared>,
    active_jobs: Arc<Mutex<HashMap<String, String>>>,
    shutdown: Arc<AtomicBool>,
}

impl JobManager {
    pub fn new(
        max_concurrent: usize,
        active_jobs: Arc<Mutex<HashMap<String, String>>>,
        shutdown: Arc<AtomicBool>,
    ) -> Arc<Self> {
        let capacity = max_concurrent.max(1);
        Arc::new(Self {
            capacity,
            slots: Mutex::new(capacity),
            slot_cv: Condvar::new(),
            shared: Arc::new(WorkerShared {
                state: Mutex::new(QueueState {
                    queues: HashMap::new(),
                    claimed: HashSet::new(),
                }),
                handler: Mutex::new(None),
                shutdown: Arc::clone(&shutdown),
            }),
            active_jobs,
            shutdown,
        })
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    /// Bind the worker dispatch function (`jobs.configure`).
    pub fn configure<F>(&self, handler: F)
    where
        F: Fn(&str) + Send + Sync + 'static,
    {
        *self.shared.handler.lock().unwrap() = Some(Arc::new(handler));
    }

    pub fn active_jobs(&self) -> Arc<Mutex<HashMap<String, String>>> {
        Arc::clone(&self.active_jobs)
    }

    pub fn shutdown(&self) {
        self.shutdown.store(true, Ordering::SeqCst);
        self.slot_cv.notify_all();
        let state = self.shared.state.lock().unwrap();
        for queue in state.queues.values() {
            queue.cond.notify_all();
        }
    }

    pub fn is_shutdown(&self) -> bool {
        self.shutdown.load(Ordering::SeqCst)
    }

    /// Acquire a run slot, queueing with a placeholder when none is free.
    ///
    /// `on_queued` is board-visibility only: its failure (and shutdown) never
    /// breaks queueing. The queued placeholder is kept as the restart marker
    /// when shutdown aborts the wait.
    pub fn acquire_slot(
        &self,
        board: &Board,
        task_id: &str,
        placeholder_text: &str,
        kind: &str,
        on_queued: Option<&dyn Fn()>,
    ) -> Result<Comment, AcquireError> {
        let mut placeholder: Option<Comment> = None;
        let mut got = false;
        {
            let mut slots = self.slots.lock().unwrap();
            if *slots > 0 {
                *slots -= 1;
                got = true;
            }
        }
        if !got {
            let queued_text = board_ops::queued_text(kind, self.capacity as i64);
            let id = board
                .post_comment(task_id, &queued_text)
                .map_err(AcquireError::Board)?;
            placeholder = Some(Comment {
                id,
                body_text: queued_text,
                is_bot: true,
            });
            tracing::info!(task = task_id, "queued for a slot");
            if let Some(callback) = on_queued
                && !self.is_shutdown()
                && std::panic::catch_unwind(std::panic::AssertUnwindSafe(callback)).is_err()
            {
                tracing::warn!(task = task_id, "queued card move failed");
            }
            while !got && !self.is_shutdown() {
                let slots = self.slots.lock().unwrap();
                let (mut slots, _) = self
                    .slot_cv
                    .wait_timeout(slots, Duration::from_secs(1))
                    .unwrap();
                if *slots > 0 {
                    *slots -= 1;
                    got = true;
                }
            }
        }
        if got && self.is_shutdown() {
            self.release_slot();
            got = false;
        }
        if !got {
            if placeholder.is_some() {
                tracing::info!(task = task_id, "leaving queued marker for restart recovery");
            }
            return Err(AcquireError::ShuttingDown);
        }

        self.active_jobs
            .lock()
            .unwrap()
            .insert(task_id.to_string(), kind.to_string());

        let result: Result<Comment, String> = match placeholder.as_ref() {
            None => board
                .post_comment(task_id, placeholder_text)
                .map(|id| Comment {
                    id,
                    body_text: placeholder_text.to_string(),
                    is_bot: true,
                }),
            Some(existing) => {
                if let Err(err) = board.edit_comment(task_id, &existing.id, placeholder_text) {
                    tracing::warn!(task = task_id, "couldn't update queued placeholder: {err}");
                }
                Ok(Comment {
                    id: existing.id.clone(),
                    body_text: placeholder_text.to_string(),
                    is_bot: true,
                })
            }
        };
        match result {
            Ok(comment) => Ok(comment),
            Err(err) => {
                self.release_slot();
                self.active_jobs.lock().unwrap().remove(task_id);
                Err(AcquireError::Board(err))
            }
        }
    }

    /// Release the slot + active entry (`jobs.finish_job` removes only the entry).
    pub fn finish_job(&self, task_id: &str) {
        self.active_jobs.lock().unwrap().remove(task_id);
    }

    /// Release a held slot (`RUN_SLOTS.release`). Called once per acquire.
    pub fn release_slot(&self) {
        let mut slots = self.slots.lock().unwrap();
        if *slots < self.capacity {
            *slots += 1;
        }
        drop(slots);
        self.slot_cv.notify_one();
    }

    fn ensure_queue_locked(&self, task_id: &str, state: &mut QueueState) -> Arc<Queue> {
        if let Some(queue) = state.queues.get(task_id) {
            return Arc::clone(queue);
        }
        let queue = Arc::new(Queue::default());
        state.queues.insert(task_id.to_string(), Arc::clone(&queue));
        let shared = Arc::clone(&self.shared);
        let tid = task_id.to_string();
        let q = Arc::clone(&queue);
        thread::spawn(move || Self::worker(shared, &tid, q));
        queue
    }

    fn worker(shared: Arc<WorkerShared>, task_id: &str, queue: Arc<Queue>) {
        loop {
            let mut items = queue.items.lock().unwrap();
            let deadline = Instant::now() + IDLE_POLL;
            while items.is_empty() {
                if shared.shutdown.load(Ordering::SeqCst) {
                    break;
                }
                let now = Instant::now();
                if now >= deadline {
                    drop(items);
                    let mut state = shared.state.lock().unwrap();
                    let empty = state.queues.get(task_id).is_none_or(|q| q.is_empty());
                    if empty {
                        state.queues.remove(task_id);
                        return;
                    }
                    items = queue.items.lock().unwrap();
                    continue;
                }
                let remaining = deadline.saturating_duration_since(now);
                items = queue.cond.wait_timeout(items, remaining).unwrap().0;
            }
            if items.is_empty() && shared.shutdown.load(Ordering::SeqCst) {
                // Shutdown leaves pending items asleep; workers exit only when
                // the manager is dropped/restarted.
                drop(items);
                thread::sleep(Duration::from_millis(50));
                continue;
            }
            items.pop_front();
            drop(items);

            if shared.shutdown.load(Ordering::SeqCst) {
                continue;
            }
            let handler = shared.handler.lock().unwrap().clone();
            let Some(handler) = handler else {
                tracing::warn!(task = task_id, "no job handler configured; skipping");
                continue;
            };
            shared
                .state
                .lock()
                .unwrap()
                .claimed
                .insert(task_id.to_string());
            let outcome =
                std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| handler(task_id)));
            if let Err(err) = outcome {
                tracing::error!(task = task_id, "handling failed: {err:?}");
            }
            let mut state = shared.state.lock().unwrap();
            state.claimed.remove(task_id);
            if state.queues.get(task_id).is_none_or(|q| q.is_empty()) {
                state.queues.remove(task_id);
                return;
            }
        }
    }

    pub fn enqueue(&self, task_id: &str) {
        if self.is_shutdown() {
            return;
        }
        let mut state = self.shared.state.lock().unwrap();
        let queue = self.ensure_queue_locked(task_id, &mut state);
        if queue.is_empty() {
            queue.push();
        }
    }

    /// Force one queued run even while the card's worker is mid-turn.
    pub fn enqueue_now(&self, task_id: &str) {
        if self.is_shutdown() {
            return;
        }
        let mut state = self.shared.state.lock().unwrap();
        let queue = self.ensure_queue_locked(task_id, &mut state);
        queue.push();
    }

    /// Force exactly one follow-up run, dropping pending unclaimed items.
    pub fn enqueue_once_now(&self, task_id: &str) {
        if self.is_shutdown() {
            return;
        }
        let mut state = self.shared.state.lock().unwrap();
        let queue = self.ensure_queue_locked(task_id, &mut state);
        queue.clear();
        queue.push();
    }

    /// Drain pending unclaimed items; keep the queue entry registered.
    pub fn cancel_queued(&self, task_id: &str) -> bool {
        let state = self.shared.state.lock().unwrap();
        match state.queues.get(task_id) {
            Some(queue) => queue.clear(),
            None => false,
        }
    }

    pub fn is_busy(&self, task_id: &str) -> bool {
        self.shared
            .state
            .lock()
            .unwrap()
            .queues
            .contains_key(task_id)
    }

    pub fn has_pending(&self, task_id: &str) -> bool {
        self.shared
            .state
            .lock()
            .unwrap()
            .queues
            .get(task_id)
            .is_some_and(|q| !q.is_empty())
    }

    pub fn has_claimed(&self, task_id: &str) -> bool {
        self.shared.state.lock().unwrap().claimed.contains(task_id)
    }

    pub fn queued_ids(&self) -> HashSet<String> {
        let active = self.active_jobs.lock().unwrap();
        self.shared
            .state
            .lock()
            .unwrap()
            .queues
            .keys()
            .filter(|id| !active.contains_key(*id))
            .cloned()
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;

    fn manager(max: usize, shutdown: Arc<AtomicBool>) -> Arc<JobManager> {
        JobManager::new(max, Arc::new(Mutex::new(HashMap::new())), shutdown)
    }

    #[test]
    fn enqueue_collapses_duplicate_items() {
        let shutdown = Arc::new(AtomicBool::new(false));
        let jobs = manager(1, Arc::clone(&shutdown));
        let (tx, rx) = mpsc::channel();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let rel = Arc::clone(&release);
        jobs.configure(move |_| {
            tx.send(()).ok();
            let (lock, cv) = &*rel;
            let mut started = lock.lock().unwrap();
            while !*started {
                started = cv.wait(started).unwrap();
            }
        });
        jobs.enqueue("c1");
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        jobs.enqueue("c1");
        jobs.enqueue("c1");
        assert!(jobs.has_pending("c1"));
        let queue = jobs
            .shared
            .state
            .lock()
            .unwrap()
            .queues
            .get("c1")
            .unwrap()
            .clone();
        assert_eq!(queue.items.lock().unwrap().len(), 1);
        let (lock, cv) = &*release;
        *lock.lock().unwrap() = true;
        cv.notify_all();
        shutdown.store(true, Ordering::SeqCst);
        jobs.shutdown();
    }

    #[test]
    fn enqueue_once_now_rapid_clicks_leave_single_item() {
        let shutdown = Arc::new(AtomicBool::new(false));
        let jobs = manager(1, Arc::clone(&shutdown));
        let (tx, rx) = mpsc::channel();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let rel = Arc::clone(&release);
        jobs.configure(move |_| {
            tx.send(()).ok();
            let (lock, cv) = &*rel;
            let mut started = lock.lock().unwrap();
            while !*started {
                started = cv.wait(started).unwrap();
            }
        });
        jobs.enqueue("c1");
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        for _ in 0..5 {
            jobs.enqueue_once_now("c1");
        }
        let queue = jobs
            .shared
            .state
            .lock()
            .unwrap()
            .queues
            .get("c1")
            .unwrap()
            .clone();
        assert_eq!(queue.items.lock().unwrap().len(), 1);
        let (lock, cv) = &*release;
        *lock.lock().unwrap() = true;
        cv.notify_all();
        shutdown.store(true, Ordering::SeqCst);
        jobs.shutdown();
    }

    #[test]
    fn cancel_queued_drains_pending_and_keeps_entry() {
        let shutdown = Arc::new(AtomicBool::new(false));
        let jobs = manager(1, Arc::clone(&shutdown));
        let (tx, rx) = mpsc::channel();
        let release = Arc::new((Mutex::new(false), Condvar::new()));
        let rel = Arc::clone(&release);
        jobs.configure(move |_| {
            tx.send(()).ok();
            let (lock, cv) = &*rel;
            let mut started = lock.lock().unwrap();
            while !*started {
                started = cv.wait(started).unwrap();
            }
        });
        jobs.enqueue("c1");
        rx.recv_timeout(Duration::from_secs(2)).unwrap();
        jobs.enqueue_now("c1");
        assert!(jobs.has_pending("c1"));
        assert!(jobs.cancel_queued("c1"));
        assert!(!jobs.has_pending("c1"));
        assert!(jobs.is_busy("c1"));
        assert!(!jobs.cancel_queued("c1"));
        let (lock, cv) = &*release;
        *lock.lock().unwrap() = true;
        cv.notify_all();
        shutdown.store(true, Ordering::SeqCst);
        jobs.shutdown();
    }

    #[test]
    fn enqueue_is_noop_when_shutdown() {
        let shutdown = Arc::new(AtomicBool::new(true));
        let jobs = manager(1, Arc::clone(&shutdown));
        jobs.enqueue("c1");
        jobs.enqueue_now("c1");
        jobs.enqueue_once_now("c1");
        assert!(!jobs.is_busy("c1"));
        assert!(jobs.queued_ids().is_empty());
        assert!(!jobs.cancel_queued("c1"));
    }
}
