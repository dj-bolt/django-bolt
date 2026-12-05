//! WebSocket message types for communication between Actix actor and Python handler

use actix::Message;

/// Message types for communication between Actix actor and Python handler
#[derive(Debug)]
pub enum WsMessage {
    /// Text message from client
    Text(String),
    /// Binary message from client
    Binary(Vec<u8>),
    /// Client disconnected
    Disconnect { code: u16 },
    /// Send text to client (from Python)
    SendText(String),
    /// Send binary to client (from Python)
    SendBinary(Vec<u8>),
    /// Close connection (from Python)
    Close { code: u16, reason: String },
}

/// The handler read the disconnect. It can send no more messages.
#[derive(Message)]
#[rtype(result = "()")]
pub struct DisconnectRead;

/// Actix message for sending data to client
#[derive(Message)]
#[rtype(result = "()")]
pub struct SendToClient(pub WsMessage);
