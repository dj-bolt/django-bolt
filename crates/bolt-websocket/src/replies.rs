//! One pending reply per connection. A bounded Tokio queue allocates a block
//! of 32 replies on 64-bit systems, even when its capacity is one.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use actix_http::ws::Message;
use tokio::sync::{Notify, Semaphore, oneshot};

#[derive(Debug)]
struct Reply {
    message: Message,
    taken: oneshot::Sender<()>,
}

#[derive(Debug)]
struct Slot {
    pending: Mutex<Option<Reply>>,
    space: Semaphore,
    ready: Notify,
    draining: AtomicBool,
}

#[derive(Debug)]
pub(crate) struct ReplySender(Arc<Slot>);
pub(crate) struct Replies(Arc<Slot>);

pub(crate) fn channel() -> (Arc<ReplySender>, Replies) {
    let slot = Arc::new(Slot {
        pending: Mutex::new(None),
        space: Semaphore::new(1),
        ready: Notify::new(),
        draining: AtomicBool::new(false),
    });
    (Arc::new(ReplySender(slot.clone())), Replies(slot))
}

impl ReplySender {
    /// The stream confirms a reply when it takes it for output.
    pub(crate) async fn send(&self, message: Message) -> Result<(), ()> {
        let slot = &self.0;
        if slot.draining.load(Ordering::Acquire) {
            return Err(());
        }
        let permit = slot.space.acquire().await.map_err(|_| ())?;
        let (taken, confirmed) = oneshot::channel();
        {
            let mut pending = slot.pending.lock().unwrap();
            if slot.space.is_closed() {
                return Err(());
            }
            *pending = Some(Reply { message, taken });
            // Only the stream can free this slot, even if the caller cancels the send.
            permit.forget();
        }
        slot.ready.notify_one();
        confirmed.await.map_err(|_| ())
    }

    /// Keep the queued reply, but refuse later sends once Python sees the disconnect.
    pub(crate) fn disconnect_read(&self) {
        self.0.draining.store(true, Ordering::Release);
        self.0.ready.notify_one();
    }
}

impl Drop for ReplySender {
    fn drop(&mut self) {
        self.disconnect_read();
    }
}

impl Replies {
    pub(crate) async fn recv(&self) -> Option<Message> {
        let slot = &self.0;
        loop {
            if slot.draining.load(Ordering::Acquire) {
                // The semaphore grants permits in order. Wait behind earlier sends, even
                // if a caller cancels while it waits for the slot.
                tokio::select! {
                    _ = slot.space.acquire() => return None,
                    _ = slot.ready.notified() => {}
                }
            } else if slot.space.is_closed() {
                return None;
            } else {
                slot.ready.notified().await;
            }
            let Some(reply) = slot.pending.lock().unwrap().take() else {
                // The disconnect woke us without a reply.
                continue;
            };
            // Skip a cancelled send. The handler can retry it without sending two copies.
            let confirmed = reply.taken.send(()).is_ok();
            if confirmed && matches!(reply.message, Message::Close(_)) {
                slot.space.close();
            } else {
                slot.space.add_permits(1);
            }
            if confirmed {
                return Some(reply.message);
            }
        }
    }
}

impl Drop for Replies {
    fn drop(&mut self) {
        self.0.space.close();
        // Drop the confirmation to wake a sender whose reply never reached the stream.
        self.0.pending.lock().unwrap().take();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use futures_util::FutureExt;

    #[test]
    fn the_last_sender_can_drop_with_a_pending_reply() {
        actix_web::rt::System::new().block_on(async {
            let (sender, replies) = channel();
            let mut send = Box::pin(sender.send(Message::Text("last".into())));
            assert!(futures_util::poll!(&mut send).is_pending());
            drop(send);
            drop(sender);

            assert!(matches!(replies.recv().now_or_never(), Some(None)));
        });
    }

    #[test]
    fn cancellation_discards_the_reply_and_frees_the_slot() {
        actix_web::rt::System::new().block_on(async {
            let (sender, replies) = channel();
            let mut cancelled = Box::pin(sender.send(Message::Text("cancelled".into())));
            assert!(futures_util::poll!(&mut cancelled).is_pending());
            drop(cancelled);
            assert!(replies.recv().now_or_never().is_none());
            let mut retry = Box::pin(sender.send(Message::Text("retry".into())));
            assert!(futures_util::poll!(&mut retry).is_pending());
            assert!(matches!(replies.recv().await, Some(Message::Text(t)) if t == "retry"));
            retry.await.unwrap();
        });
    }

    #[test]
    fn disconnect_drains_waiters_but_rejects_new_sends() {
        actix_web::rt::System::new().block_on(async {
            let (sender, replies) = channel();
            let mut first = Box::pin(sender.send(Message::Text("a".into())));
            let mut second = Box::pin(sender.send(Message::Text("b".into())));
            assert!(futures_util::poll!(&mut first).is_pending());
            assert!(futures_util::poll!(&mut second).is_pending());
            sender.disconnect_read();
            assert_eq!(
                sender.send(Message::Close(None)).now_or_never(),
                Some(Err(()))
            );
            assert!(matches!(replies.recv().await, Some(Message::Text(t)) if t == "a"));
            first.await.unwrap();
            assert!(replies.recv().now_or_never().is_none());
            assert!(futures_util::poll!(&mut second).is_pending());
            assert!(matches!(replies.recv().await, Some(Message::Text(t)) if t == "b"));
            second.await.unwrap();
            assert!(matches!(replies.recv().now_or_never(), Some(None)));
        });
    }

    #[test]
    fn a_disconnect_seals_the_slot_and_keeps_the_queued_reply() {
        actix_web::rt::System::new().block_on(async {
            let (sender, replies) = channel();
            let mut queued = Box::pin(sender.send(Message::Text("queued".into())));
            assert!(futures_util::poll!(&mut queued).is_pending());
            sender.disconnect_read();
            assert!(matches!(
                sender.send(Message::Text("late".into())).now_or_never(),
                Some(Err(()))
            ));
            assert!(matches!(replies.recv().await, Some(Message::Text(t)) if t == "queued"));
            queued.await.unwrap();
            assert!(matches!(replies.recv().now_or_never(), Some(None)));
        });
    }
}
