#![no_std]
#![no_main]

use defmt::*;
use embassy_executor::Spawner;
use embassy_rp::bind_interrupts;
use embassy_rp::gpio::{Level, Output};
use embassy_rp::i2c::{Config, I2c};
use embassy_rp::peripherals::I2C0;
use embassy_time::{Duration, Timer};
use {defmt_rtt as _, panic_probe as _};

// Embedded graphics dependencies
use embedded_graphics::{
    mono_font::MonoTextStyle,
    pixelcolor::BinaryColor,
    prelude::*,
    text::{Baseline, Text},
};
use ssd1306::{prelude::*, I2CDisplayInterface, Ssd1306};

// Configure I2C0 interrupt
bind_interrupts!(struct Irqs {
    I2C0_IRQ => embassy_rp::i2c::InterruptHandler<I2C0>;
});

#[embassy_executor::main]
async fn main(_spawner: Spawner) {
    info!("Starting OLED display example");
    let p = embassy_rp::init(Default::default());
    
    // Using the correct pins: SDA = GPIO 4, SCL = GPIO 5
    let sda = p.PIN_4;
    let scl = p.PIN_5;
    
    // Configure I2C with specific settings for display
    let mut config = Config::default();
    config.frequency = 400_000; // 400 kHz
    
    // Create I2C instance
    let i2c = I2c::new_blocking(p.I2C0, scl, sda, config);
    
    // Create OLED display interface
    info!("Initializing OLED display");
    let interface = I2CDisplayInterface::new(i2c);
    
    // Create and initialize the display driver
    let mut display = Ssd1306::new(
        interface,
        DisplaySize128x64,
        DisplayRotation::Rotate0
    ).into_buffered_graphics_mode();
    
    // Initialize the display
    display.init().unwrap();
    
    // Clear the display
    display.clear(BinaryColor::Off).unwrap();
    
    // Create a text style
    let text_style = MonoTextStyle::new(
        &embedded_graphics::mono_font::ascii::FONT_6X10,
        BinaryColor::On
    );
    
    // Write text to the display
    Text::with_baseline(
        "Hello, OLED!",
        Point::new(20, 20),
        text_style,
        Baseline::Top
    )
    .draw(&mut display)
    .unwrap();
    
    // Update the display
    display.flush().unwrap();
    info!("Text written to OLED display");
    
    // Blink LED to indicate the program is running
    let mut led = Output::new(p.PIN_25, Level::Low);
    
    loop {
        led.set_high();
        Timer::after(Duration::from_millis(500)).await;
        led.set_low();
        Timer::after(Duration::from_millis(500)).await;
    }
}